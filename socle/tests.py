import base64
import hashlib
import json
import os
from contextlib import ContextDecorator
from importlib import import_module
from io import BytesIO
import re
import runpy
import smtplib
import socket
import subprocess
import sys
import ssl
import urllib.error
import tarfile
import tempfile
import threading
import time
from io import StringIO
from urllib.parse import parse_qsl, unquote, urlsplit
from pathlib import Path
from datetime import datetime, timedelta
from unittest import mock
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import Group, Permission
from django.contrib.sessions.models import Session
from django.apps import apps
from django.contrib.auth.tokens import default_token_generator
from django import forms
from django.core import mail
from django.core.exceptions import ValidationError
from django.contrib.auth.forms import SetPasswordForm
from django.test import RequestFactory, SimpleTestCase
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.template.loader import get_template
from django.utils.functional import SimpleLazyObject
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import get_resolver, reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.utils import timezone
from PIL import Image as Pil

from socle import debit, donnees, dropbox, google, nextcloud, s3, sauvegarde, verifications, versions
from config.urls import urlpatterns as modules
from orgues.models import EFFACE, Entretien, Facteur, Orgue, Reservation, Signalement, Usage
from planning.acces import creer
from planning.models import Autorisation, Lien, Absence, Celebration, Exterieur, Fonction, GroupeOffice, Habitude, Office, Poste, TypeOffice
from repertoire.models import Chant, Import, Moment, Partition, Programme, Recueil, RecueilPersonnalise, Reference, Temps
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken

from .depart import anonymiser
from .apps import MAITRE, NOUVEAUX, TECHNIQUE, installer, separer_reglages
from .fuseau import activer_fuseau
from .emails import ETATS, MODELES, apercu, composer, envoyer, envoyer_compte, lien_valide, mail_configure, reglages, rendre, verifier_html
from django.core.mail.backends import smtp

from .forms import RUBRIQUES, ProfilForm, ServeurEmailForm, UtilisateurForm
from .views import cartes_reglages, chercher_reglages, mots_cles
from . import double_auth as da
from .double_auth import ChoixForm
from .droits import catalogue, dernier_administrateur, droits, peut_gerer, titulaires
from .entetes import politique_de_contenu
from .liens import chemin_acces, generateur
from .journal import demandeur, purger
from .vues_double_auth import MotDePasseForm
from .vues_assistant import ECRANS
from .recapitulatif import MAX_LIGNES, envoyer as recapituler
from .chiffrement import chiffrer, dechiffrer
from .models import PALETTE, EmplacementSauvegarde, ImageMediatheque, Instance, Journal, Lieu, Notification, ReglageEmail, ReglageSauvegarde, SecondFacteur, Utilisateur, VersionPubliee, trier

urlpatterns = [route for module in modules if not module.namespace for route in module.url_patterns]  # OAuth : voir assistants/tests.py
MDP = "un-mot-de-passe-long"


def permission(nom):
    return Permission.objects.get(codename=nom)


class avec_mail(ContextDecorator):
    """Un serveur d'e-mails réglé en base, le temps d'un test ou d'un bloc."""

    def __init__(self, hote="smtp.exemple.org"):
        self.hote = hote

    def __enter__(self):
        ReglageEmail.objects.update_or_create(pk=1, defaults={"hote": self.hote})

    def __exit__(self, *erreur):
        ReglageEmail.objects.all().delete()


# Les pages se testent sur une instance installée : sans compte, l'assistant d'installation les cacherait (voir InstallationTests).
installee = patch("socle.vues_installation.ouvert", new=lambda: False)


class Base(TestCase):
    installee = True

    def setUp(self):
        cache.clear()
        if self.installee:
            self.enterContext(installee)

    def compte(self, email, *noms, modele=None):
        compte = Utilisateur(email=email, prenom=email.split("@")[0], nom="Test")
        compte.set_password(MDP)
        compte.save()
        compte.user_permissions.set([permission(n) for n in noms])
        if modele:
            compte.groups.add(Group.objects.get(name=modele))
        return compte

    def entrer(self, compte):
        self.client.force_login(compte)
        return compte

    def requetes(self, url):
        """Nombre de requêtes SQL d'une page, une fois les caches remplis."""
        self.client.get(url)
        with CaptureQueriesContext(connection) as requetes:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(requetes)


class ConnexionTests(Base):
    def connecter(self, email, mdp=MDP):
        return self.client.post(reverse("connexion"), {"username": email, "password": mdp})

    def test_email_sans_tenir_compte_de_la_casse(self):
        self.compte("ana@exemple.org")
        self.assertRedirects(self.connecter("Ana@Exemple.org"), reverse("accueil"))

    def test_email_unique_sans_tenir_compte_de_la_casse(self):
        self.entrer(self.compte("ana@exemple.org", "creer_utilisateur"))
        reponse = self.client.post(reverse("utilisateur_creer"), {"prenom": "A", "nom": "B", "email": "ANA@exemple.org"})
        self.assertContains(reponse, "Un compte existe déjà")

    def test_compte_desactive(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        Utilisateur.objects.update(is_active=False)
        self.assertEqual(self.client.get(reverse("accueil")).status_code, 302)
        self.assertEqual(self.connecter(compte.email).status_code, 200)

    def test_blocage_apres_trop_d_echecs(self):
        self.compte("ana@exemple.org")
        for _ in range(10):
            self.connecter("ana@exemple.org", "faux")
        self.assertContains(self.connecter("ana@exemple.org"), "Trop d&#x27;essais")


class LienTests(Base):
    def choisir(self, chemin, mdp="nouveau-mot-de-passe-1"):
        reponse = self.client.get(chemin, follow=True)
        if not reponse.context["validlink"]:
            return False
        self.client.post(reponse.request["PATH_INFO"], {"new_password1": mdp, "new_password2": mdp})
        return True

    def test_usage_unique(self):
        compte = self.compte("ana@exemple.org")
        chemin = chemin_acces(compte)
        self.assertTrue(self.choisir(chemin))
        compte.refresh_from_db()
        self.assertTrue(compte.check_password("nouveau-mot-de-passe-1"))
        self.client.logout()
        self.assertFalse(self.choisir(chemin))

    def test_expiration(self):
        chemin = chemin_acces(self.compte("ana@exemple.org"))
        futur = datetime.now() + timedelta(days=3, minutes=1)
        with mock.patch.object(generateur, "_now", return_value=futur):
            self.assertFalse(self.choisir(chemin))

    def test_premier_responsable(self):
        sortie = mock.Mock()
        call_command("create_admin", "chef@exemple.org", "--first-name=Chef", "--last-name=Test", stdout=sortie)
        texte = "".join(a.args[0] for a in sortie.write.call_args_list)
        self.assertTrue(self.choisir(re.search(r"http://[^/]+(\S+)", texte)[1]))
        compte = Utilisateur.objects.get()
        self.assertEqual(len(droits(compte)), catalogue().count())

    def test_responsable_devient_administrateur(self):
        compte = self.compte("chef@exemple.org")
        call_command("create_admin", "CHEF@exemple.org", "--first-name=Chef", "--last-name=Test", stdout=mock.Mock())
        compte = Utilisateur.objects.get()
        self.assertTrue(compte.is_superuser)
        self.assertEqual(len(droits(compte)), catalogue().count())
        self.assertTrue(compte.has_perm("socle.attribuer_droits"))

    @avec_mail()
    def test_envoi_par_email(self):
        cible = self.compte("ana@exemple.org")
        self.entrer(self.compte("chef@exemple.org", "generer_lien"))
        self.client.post(reverse("utilisateur_lien", args=[cible.pk]), {"envoyer": "1"})
        self.client.logout()
        self.client.post(reverse("password_reset"), {"email": cible.email})
        self.assertEqual([m.to for m in mail.outbox], [[cible.email]] * 2)
        self.assertIn("http://testserver/password/set/", mail.outbox[1].body)


class CalculTests(Base):
    def test_rien_par_defaut(self):
        self.assertEqual(droits(self.compte("ana@exemple.org")), set())

    def test_modeles_copies_puis_independants(self):
        compte = self.compte("ana@exemple.org", "modifier_instance", modele=MAITRE)
        compte.groups.add(Group.objects.get(name=TECHNIQUE))
        self.assertEqual(len(droits(compte)), catalogue().count())
        compte.user_permissions.remove(permission("modifier_instance"))
        self.assertFalse(Utilisateur.objects.get().has_perm("socle.modifier_instance"))
        self.assertTrue(Utilisateur.objects.get().has_perm("socle.voir_journal"))
        # Le gabarit n'agit plus sur le compte, ni pour donner ni pour retirer.
        Group.objects.get(name=MAITRE).permissions.add(permission("modifier_instance"))
        Group.objects.get(name=TECHNIQUE).permissions.remove(permission("voir_journal"))
        compte = Utilisateur.objects.get()
        self.assertFalse(compte.has_perm("socle.modifier_instance"))
        self.assertTrue(compte.has_perm("socle.voir_journal"))

    def test_modeles_de_depart(self):
        self.assertEqual(Group.objects.count(), 5)
        maitre = droits(self.compte("m@exemple.org", modele=MAITRE))
        self.assertNotIn("socle.modifier_instance", maitre)
        self.assertNotIn("socle.attribuer_droits", droits(self.compte("t@exemple.org", modele=TECHNIQUE)))


class AttributionTests(Base):
    def setUp(self):
        super().setUp()
        self.cible = self.compte("cible@exemple.org")
        self.maitre = self.entrer(self.compte("maitre@exemple.org", modele=MAITRE))
        self.url = reverse("utilisateur_droits", args=[self.cible.pk])

    def test_attribuer(self):
        groupe = Group.objects.get(name=MAITRE)
        p = permission("gerer_lieux")
        self.client.post(self.url, {f"modele_{groupe.pk}": "on"} | {f"droit_{q.pk}": "on" for q in groupe.permissions.all() if q != p})
        self.assertEqual(droits(self.cible), droits(self.maitre) - {"socle.gerer_lieux"})
        self.assertIn("Maître de chapelle : oui", Journal.objects.get().detail)

    def test_donner_un_droit_qu_on_n_a_pas(self):
        p, groupe = permission("modifier_instance"), Group.objects.get(name=TECHNIQUE)
        self.client.post(self.url, {f"droit_{p.pk}": "on", f"modele_{groupe.pk}": "on"})
        self.assertEqual(droits(self.cible), set())

    def test_enregistrer_ne_retire_pas_un_droit_qu_on_n_a_pas(self):
        self.cible.user_permissions.add(permission("modifier_instance"))
        self.cible.groups.add(Group.objects.get(name=TECHNIQUE))
        self.client.post(self.url, {})
        self.assertIn("socle.modifier_instance", droits(self.cible))

    def test_modele_ne_recoit_pas_un_droit_qu_on_n_a_pas(self):
        interdit, permis = permission("modifier_instance"), permission("gerer_lieux")
        self.client.post(reverse("modele_creer"), {"name": "X", f"droit_{interdit.pk}": "on", f"droit_{permis.pk}": "on"})
        self.assertEqual(list(Group.objects.get(name="X").permissions.all()), [permis])

    def test_supprimer_un_modele_plus_puissant(self):
        groupe = Group.objects.get(name=TECHNIQUE)
        self.assertEqual(self.client.post(reverse("modele_supprimer", args=[groupe.pk])).status_code, 403)
        self.assertTrue(Group.objects.filter(pk=groupe.pk).exists())

    def test_compte_plus_puissant_intouchable(self):
        self.cible.user_permissions.add(permission("modifier_instance"))
        for actif in (True, False):
            Utilisateur.objects.filter(pk=self.cible.pk).update(is_active=actif)
            for nom in ("utilisateur_modifier", "utilisateur_lien", "utilisateur_activer"):
                with self.subTest(nom=nom, actif=actif):
                    self.assertEqual(self.client.post(reverse(nom, args=[self.cible.pk])).status_code, 403)

    def test_desactiver(self):
        self.client.post(reverse("utilisateur_activer", args=[self.cible.pk]), {"actif": "0"})
        self.cible.refresh_from_db()
        self.assertFalse(self.cible.is_active)
        reponse = self.client.post(reverse("utilisateur_activer", args=[self.maitre.pk]), {"actif": "0"})
        self.assertEqual(reponse.status_code, 403)


class ModelesTests(Base):
    """Un modèle n'est qu'un gabarit : le modifier ne change les comptes qui l'ont que si l'on y consent."""

    def setUp(self):
        super().setUp()
        self.entrer(self.compte("maitre@exemple.org", modele=MAITRE))
        self.modele = Group.objects.create(name="Test")
        self.modele.permissions.add(permission("gerer_lieux"))
        self.ana, self.bob = self.compte("ana@exemple.org", modele="Test"), self.compte("bob@exemple.org", modele="Test")
        self.url = reverse("modele_modifier", args=[self.modele.pk])

    def poster(self, *noms, **plus):
        return self.client.post(self.url, {"name": "Test"} | {f"droit_{permission(n).pk}": "on" for n in noms} | plus)

    def test_attribuer_copie_les_droits(self):
        self.assertEqual(droits(self.ana), {"socle.gerer_lieux"})
        self.modele.permissions.add(permission("voir_journal"))  # ne bouge pas, sans accord
        self.assertEqual(droits(self.ana), {"socle.gerer_lieux"})

    def test_modifier_demande_avant_d_appliquer(self):
        self.bob.user_permissions.add(permission("voir_utilisateurs"))  # personnalisé à la main
        reponse = self.poster("gerer_lieux", "voir_journal")
        self.assertTemplateUsed(reponse, "socle/modele_appliquer.html")
        self.assertEqual({c.pk: e for c, e, g in reponse.context["lignes"]}, {self.ana.pk: False, self.bob.pk: True})
        self.assertEqual(reponse.context["n"], 1)
        self.assertEqual(list(self.modele.permissions.values_list("codename", flat=True)), ["gerer_lieux"])  # rien d'enregistré encore

    def test_refuser_n_y_touche_pas(self):
        self.poster("gerer_lieux", "voir_journal", appliquer="0")
        self.assertEqual({p.codename for p in self.modele.permissions.all()}, {"gerer_lieux", "voir_journal"})
        self.assertEqual(droits(self.ana), {"socle.gerer_lieux"})
        nouveau = self.compte("cy@exemple.org")
        nouveau.groups.add(self.modele)  # les futures attributions, elles, suivent
        self.assertEqual(droits(nouveau), {"socle.gerer_lieux", "socle.voir_journal"})

    def test_appliquer_aux_cases_cochees(self):
        self.poster("gerer_lieux", "voir_journal", appliquer="1", comptes=[self.ana.pk])
        self.assertEqual(droits(self.ana), {"socle.gerer_lieux", "socle.voir_journal"})
        self.assertEqual(droits(self.bob), {"socle.gerer_lieux"})
        self.assertIn("ana Test", Journal.objects.get(action="Modèle de droits enregistré").detail)

    def test_appliquer_un_retrait_garde_ce_qu_un_autre_modele_donne(self):
        autre = Group.objects.create(name="Autre")
        autre.permissions.add(permission("gerer_lieux"))
        self.ana.groups.add(autre)
        self.bob.user_permissions.add(permission("voir_journal"))  # droit propre, sans modèle
        self.poster(appliquer="1", comptes=[self.ana.pk, self.bob.pk])
        self.assertEqual(droits(self.ana), {"socle.gerer_lieux"})
        self.assertEqual(droits(self.bob), {"socle.voir_journal"})

    def test_appliquer_ignore_les_comptes_plus_puissants(self):
        Utilisateur.objects.filter(pk=self.bob.pk).update(is_superuser=True)  # le maître ne peut pas gérer un administrateur
        reponse = self.poster("gerer_lieux", "voir_journal")
        self.assertEqual({c.pk: g for c, e, g in reponse.context["lignes"]}, {self.ana.pk: True, self.bob.pk: False})
        self.assertEqual(reponse.context["n"], 1)
        self.poster("gerer_lieux", "voir_journal", appliquer="1", comptes=[self.ana.pk, self.bob.pk])  # POST forgé
        self.assertEqual(droits(self.ana), {"socle.gerer_lieux", "socle.voir_journal"})
        self.assertEqual(set(self.bob.user_permissions.values_list("codename", flat=True)), {"gerer_lieux"})

    def test_droits_d_un_compte_plus_puissant_refuses(self):
        fort = self.compte("fort@exemple.org", "modifier_instance")  # le maître n'a pas ce droit
        self.entrer(self.compte("gere@exemple.org", "attribuer_droits"))
        self.assertEqual(self.client.get(reverse("utilisateur_droits", args=[fort.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("utilisateur_droits", args=[fort.pk]), {}).status_code, 403)

    def test_renommer_sans_demander(self):
        self.assertRedirects(self.poster("gerer_lieux", name="Autre nom"), reverse("modeles"))


class DroitsPropresMigrationTests(TransactionTestCase):
    """La copie des droits des modèles dans les droits propres ne change ce que personne peut faire."""

    def test_personne_ne_gagne_ni_ne_perd(self):
        executeur = MigrationExecutor(connection)
        executeur.migrate([("socle", "0029_dates_et_nom_double_auth")])
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes()))
        etat = executeur.loader.project_state([("socle", "0029_dates_et_nom_double_auth")]).apps
        Compte, Droit, Modele = etat.get_model("socle", "Utilisateur"), etat.get_model("auth", "Permission"), etat.get_model("auth", "Group")
        a, b, c = (Droit.objects.get(codename=n) for n in ("gerer_lieux", "voir_journal", "voir_utilisateurs"))
        un, deux = Modele.objects.create(name="Un"), Modele.objects.create(name="Deux")
        un.permissions.set([a, b])
        deux.permissions.set([b, c])
        attendu = {}
        for nom, modeles, propres, retires, attendus in [
            ("zero", [], [], [], set()),
            ("zero_propre", [], [a], [], {a}),
            ("un", [un], [], [], {a, b}),
            ("deux", [un, deux], [], [], {a, b, c}),
            ("retire", [un], [c], [b], {a, c}),
            ("retire_propre", [], [a], [a], set()),
            ("retire_deux_groupes", [un, deux], [], [b], {a, c}),  # b est dans les deux modèles : retiré des deux
        ]:
            compte = Compte.objects.create(email=f"{nom}@exemple.org", prenom=nom, nom=nom, debut_semaine=0)
            compte.groups.set(modeles)
            compte.user_permissions.set(propres)
            compte.droits_retires.set(retires)
            attendu[compte.pk] = attendus
        executeur = MigrationExecutor(connection)
        executeur.migrate([("socle", "0030_droits_propres")])
        etat = executeur.loader.project_state([("socle", "0030_droits_propres")]).apps
        for compte in etat.get_model("socle", "Utilisateur").objects.filter(pk__in=attendu):
            with self.subTest(compte.prenom):
                self.assertEqual({p.pk for p in compte.user_permissions.all()}, {p.pk for p in attendu[compte.pk]})


class AnnuaireModelesMigrationTests(TransactionTestCase):
    """Le droit « voir l'annuaire » va aux deux modèles de départ et à leurs comptes, à personne d'autre."""

    def test_donne_aux_modeles_et_a_leurs_comptes(self):
        cible = [("socle", "0034_annuaire")]
        executeur = MigrationExecutor(connection)
        executeur.migrate(cible)
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes()))
        etat = executeur.loader.project_state(cible).apps
        Compte, Droit, Modele = etat.get_model("socle", "Utilisateur"), etat.get_model("auth", "Permission"), etat.get_model("auth", "Group")
        annuaire, autre = Droit.objects.get(codename="voir_annuaire"), Droit.objects.get(codename="voir_journal")
        technique, maitre, autre_modele = (Modele.objects.get_or_create(name=n)[0] for n in (TECHNIQUE, MAITRE, "Chantre"))
        for m in (technique, maitre, autre_modele):
            m.permissions.remove(annuaire)
        comptes = {}
        for nom, modele in [("tech", technique), ("maitre", maitre), ("chantre", autre_modele)]:
            comptes[nom] = Compte.objects.create(email=f"{nom}@exemple.org", prenom=nom, nom=nom, debut_semaine=0)
            comptes[nom].groups.set([modele])
            comptes[nom].user_permissions.set([autre])
        MigrationExecutor(connection).migrate([("socle", "0035_annuaire_modeles_de_depart")])
        self.assertEqual(set(Modele.objects.filter(permissions=annuaire).values_list("name", flat=True)), {TECHNIQUE, MAITRE})
        for nom, attendu in {"tech": True, "maitre": True, "chantre": False}.items():
            propres = set(Compte.objects.get(pk=comptes[nom].pk).user_permissions.all())
            self.assertEqual(annuaire in propres, attendu, nom)
            self.assertIn(autre, propres)  # rien retiré


class AnnuaireInstallationTests(TestCase):
    def test_modeles_de_depart(self):
        for nom in (TECHNIQUE, MAITRE):
            self.assertTrue(Group.objects.get(name=nom).permissions.filter(codename="voir_annuaire").exists())


class PagesTests(Base):
    """Toute nouvelle page doit être ajoutée à PUBLIQUES ou PERSONNELLES, ou exiger un droit."""

    PUBLIQUES = {"connexion", "password_reset", "password_reset_confirm", "acces", "acces_proposer", "agenda", "logo", "icone", "demander_orgue", "verification", "page_mentions", "page_donnees", "page_cookies"}
    PUBLIQUES |= {f"installation{etape}" for etape in ("", "_jeton", "_restauration", "_identite", "_email", "_mot_de_passe")}  # 404 dès le premier compte
    PUBLIQUES |= {"mcp", "ressource_mcp", "ressource", "serveur_oauth"}  # sans session : un jeton, ou rien de privé (assistants/tests.py)
    PUBLIQUES |= {route.name for route in urlpatterns if route.name.endswith("_lien") and "jeton" in str(route.pattern)}
    PERSONNELLES = {"accueil", "deconnexion", "profil", "identite", "accord", "accord_retirer", "export_profil", "password_change", "notifications", "notifications_nouvelles", "notifications_tout", "notification_ouvrir", "notification_agir"}
    PERSONNELLES |= {n for n in ("double_auth", "double_auth_activer", "double_auth_confirmer", "double_auth_codes", "double_auth_retirer_email", "double_auth_retirer_application", "double_auth_oublier", "double_auth_nom")}
    PERSONNELLES |= {"office", "office_lectures", "poste_repondre", "absences", "absence_creer", "absence_supprimer", "abonnement"}
    # Réponse 404 sans droit : elles ne disent pas si la partition existe.
    PERSONNELLES |= {"partition", "partition_modifier", "partition_supprimer", "partition_proposer"}
    # Réponse 404 hors de l'assistant d'installation qui vient de créer le compte.
    PERSONNELLES |= {"installation_organisation", "installation_langue", "installation_fuseau", "installation_fin"}
    PERSONNELLES |= {"chant", "chant_partition", "programmes_periode", "maker_office"} | {f"programme_{n}" for n in ("composer", "ligne", "chercher", "publier", "depublier", "pdf", "lectures", "fichier", "retirer")}

    def adresses(self, pk):
        for route in urlpatterns:
            if route.name not in self.PUBLIQUES:
                yield route.name, reverse(route.name, args=[pk] if "<int:pk>" in str(route.pattern) else ["orgue_recue"] if "<email:cle>" in str(route.pattern) else ["local"] if "<slug:mode>" in str(route.pattern) else ["identite"] if "<slug:nom>" in str(route.pattern) else [])

    def test_anonyme(self):
        for nom, url in self.adresses(1):
            with self.subTest(nom):
                # La déconnexion d'un anonyme le renvoie simplement à la connexion.
                self.assertIn(reverse("connexion"), self.client.post(url).headers.get("Location", ""))

    def test_sans_droit(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        for nom, url in self.adresses(compte.pk):
            if nom not in self.PERSONNELLES:
                with self.subTest(nom):
                    self.assertEqual(self.client.post(url).status_code, 403)

    def test_avec_tous_les_droits(self):
        call_command("create_admin", "chef@exemple.org", "--first-name=Chef", "--last-name=Test", stdout=mock.Mock())
        compte = self.entrer(Utilisateur.objects.get())
        pks = {"lieu": Lieu.objects.create(nom="Chapelle").pk, "modele": Group.objects.first().pk}
        pks |= {"type": TypeOffice.objects.first().pk, "fonction": Fonction.objects.first().pk}
        pks["celebration"] = Celebration.objects.create(nom="Patron", jour=1, mois=3).pk
        pks["groupe"] = GroupeOffice.objects.create(nom="Processions").pk
        pks["mediatheque"] = ImageMediatheque.objects.create(nom="Logo", fichier="absent.png", alt="Logo").pk
        pks["exterieur"] = Exterieur.objects.create(nom="Passage").pk
        pks["absence"] = Absence.objects.create(personne=compte, debut=timezone.now(), fin=timezone.now() + timedelta(hours=1)).pk
        pks["habitude"] = Habitude.objects.create(personne=compte, fonction_id=pks["fonction"], type_id=pks["type"], jour=1, heure=datetime(2030, 1, 1, 10).time(), debut=timezone.localdate()).pk
        pks["chant"] = Chant.objects.create(titre="Ave Maria").pk
        pks |= {"moment": Moment.objects.first().pk, "temps": Temps.objects.first().pk}
        pks["partition"] = Partition.objects.create(chant_id=pks["chant"], pages=1, fichier="absent.pdf").pk
        pks["import"] = Import.objects.create(nom="repertoire.zip", fait_le=timezone.now()).pk
        pks["recueil"] = Recueil.objects.create(nom="Chants notés", sigle="CN").pk
        pks["recueil_perso"] = RecueilPersonnalise.objects.create(titre="Veillée").pk
        pks["reference"] = Reference.objects.create(recueil_id=pks["recueil"], chant_id=pks["chant"], numero="1").pk
        pks["office"] = Office.objects.create(type_id=pks["type"], debut=timezone.now(), fin=timezone.now() + timedelta(hours=1)).pk
        pks["maker"] = pks["office"]
        orgue = pks["orgue"] = Orgue.objects.create(nom="Grand orgue", lieu_id=pks["lieu"]).pk
        demain = timezone.now() + timedelta(days=1)
        pks["reservation"] = Reservation.objects.create(orgue_id=orgue, debut=demain, fin=demain + timedelta(hours=1)).pk
        pks["entretien"] = Entretien.objects.create(orgue_id=orgue, date=timezone.localdate(), objet="Accord").pk
        pks["usage"] = Usage.objects.create(nom="Concert").pk
        pks["facteur"] = Facteur.objects.create(nom="Maison Exemple").pk
        pks["signalement"] = Signalement.objects.create(orgue_id=orgue, auteur=compte, texte="Cornement").pk
        EmplacementSauvegarde.objects.create(mode="local")
        for route in urlpatterns:
            ignorees = {"deconnexion", "utilisateur_activer", "utilisateur_lien", "password_reset_confirm", "connexion", "signaler_lien", "signalement_supprimer", "verification", "double_auth_confirmer", "double_auth_codes", "double_auth_retirer_email", "double_auth_retirer_application", "double_auth_oublier", "double_auth_nom", "double_auth_retirer", "reserver_orgue_lien", "annuler_orgue_lien", "demander_orgue"}
            if route.name in ignorees | {"fonctions_ranger", "usages_ranger", "moments_ranger", "temps_ranger", "signalement_archiver", "photo", "office_annuler", "office_publier", "office_celebration", "acces", "acces_proposer", "agenda", "logo", "icone", "exterieur_lien", "exterieur_revoquer", "absence_traiter", "types_ranger", "type_programme_ranger", "chant_archiver", "recueil_fichier", "recueil_couverture", "depots_ranger", "recueil_perso_ligne", "partition", "partition_proposer", "partition_traiter", "logo_retirer", "icone_retirer", "email_retablir", "email_apercu", "email_essai", "mediatheque_image", "office_affecter", "orgue_archiver", "orgue_importer", "orgue_proposer_import", "signalement_fusionner", "reservation_supprimer", "donnees_valider", "accord_retirer", "export_profil", "export_compte", "export_exterieur", "depart_compte", "depart_exterieur", "reservation_traiter", "reservation_noter", "candidature_traiter", "autorisation_compte", "autorisation_exterieur", "autorisation_retirer_compte", "autorisation_retirer_exterieur", "autorisation_ouvrir", "notifications_tout", "notification_ouvrir", "notification_agir", "reglages_sauvegardes_maintenant", "reglages_sauvegardes_phrase", "reglages_verifications_tester", "reglages_verifications_actualiser", "attribution_cocher", "attribution_lot", "attribution_prevenir", "office_apercu", "types_lot", "chants_lot", "recueils_lot", "moments_lot", "temps_lot", "recueil_pdf_remplacer", "partition_defaut"} or route.name.startswith(("poste_", "programme_", "installation", "assistants")) or route.name in self.PUBLIQUES:
                continue
            cle = "recueil_perso" if route.name.startswith("recueil_perso") else route.name.split("_")[0]
            args = [pks.get(cle, compte.pk)] if "<int:pk>" in str(route.pattern) else ["orgue_recue"] if "<email:cle>" in str(route.pattern) else ["local"] if "<slug:mode>" in str(route.pattern) else ["identite"] if "<slug:nom>" in str(route.pattern) else []
            with self.subTest(route.name):
                # « Réglages » renvoie un administrateur sur son premier onglet, « Préparer les programmes » sur le premier office, une connexion sans demande en cours au formulaire.
                self.assertEqual(self.client.get(reverse(route.name, args=args), follow=route.name in ("reglages", "maker", "reglages_sauvegardes_connexion", "reglages_sauvegardes_google")).status_code, 200)
        self.assertContains(self.client.post(reverse("utilisateur_lien", args=[compte.pk])), "/password/set/")

    def test_lieux_et_reglages(self):
        self.entrer(self.compte("ana@exemple.org", "gerer_lieux", "regler_identite"))
        self.client.post(reverse("lieu_creer"), {"nom": "Chapelle"})
        self.client.post(reverse("lieu_supprimer", args=[Lieu.objects.get().pk]))
        self.assertFalse(Lieu.objects.exists())
        self.client.post(reverse("reglages_identite"), {"nom": "Ma paroisse", "couleur": "#0f4c5c", "entete": "logo"})
        self.assertEqual(Instance.objects.get().nom, "Ma paroisse")

    def test_couleurs(self):
        comptes = [self.compte(f"c{n}@exemple.org") for n in range(len(PALETTE) + 1)]
        self.assertEqual([c.couleur for c in comptes], [*PALETTE, PALETTE[0]])  # la palette recommence
        self.assertEqual(comptes[0].style, "--p:#98cceb;--t:#15201f")
        self.assertEqual(Exterieur.objects.create(nom="Passage").style, "--p:#e0f0f9;--t:#15201f")
        self.entrer(self.compte("chef@exemple.org", "creer_utilisateur", "modifier_utilisateur"))
        donnees = {"prenom": "Ana", "nom": "B", "email": "ana@exemple.org", "couleur": "#123456"}
        self.client.post(reverse("utilisateur_creer"), donnees)
        ana = Utilisateur.objects.get(email="ana@exemple.org")
        self.assertEqual(ana.couleur, "#123456")
        self.client.post(reverse("utilisateur_modifier", args=[ana.pk]), donnees | {"couleur": "red"})
        ana.refresh_from_db()
        self.assertEqual(ana.couleur, "#123456")

    def test_couleur_deja_prise_signalee_sans_bloquer(self):
        ana = self.compte("ana@exemple.org")
        self.entrer(self.compte("chef@exemple.org", "creer_utilisateur", "modifier_utilisateur"))
        widget = self.client.get(reverse("utilisateur_creer")).context["form"].fields["couleur"].widget
        self.assertEqual(widget.prises[ana.couleur], str(ana))
        self.assertContains(self.client.get(reverse("utilisateur_creer")), f'data-prise="{ana}"')
        donnees = {"prenom": "Bob", "nom": "B", "email": "bob@exemple.org", "couleur": ana.couleur}
        self.client.post(reverse("utilisateur_creer"), donnees)
        self.assertEqual(Utilisateur.objects.get(email="bob@exemple.org").couleur, ana.couleur)

    def test_ordre_des_personnes_sans_exemple(self):
        call_command("create_admin", "chef@exemple.org", "--first-name=Chef", "--last-name=Test", stdout=mock.Mock())
        self.entrer(Utilisateur.objects.get(email="chef@exemple.org"))
        page = self.client.get(reverse("reglages_personnes"))
        self.assertContains(page, "Par prénom")
        self.assertNotContains(page, "Anne Petit")

    def test_pages_d_erreur_dans_la_mise_en_page(self):
        self.entrer(self.compte("ana@exemple.org"))
        self.assertContains(self.client.get("/introuvable-du-tout/"), "Retour à l'accueil", status_code=404)
        from django.template.loader import render_to_string

        page = render_to_string("500.html")  # sans requête ni base, comme Django le fait
        self.assertIn("Une erreur est survenue", page)

    def test_apparence(self):
        self.entrer(self.compte("ana@exemple.org", "regler_identite"))
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)

        def envoyer(contenu=None, **champs):
            champs = {"nom": "X", "couleur": "#e3b23c", "entete": "deux"} | champs
            if contenu:
                champs["logo"] = SimpleUploadedFile("x.png", contenu, "image/png")
            with self.captureOnCommitCallbacks(execute=True):
                return self.client.post(reverse("reglages_identite"), champs)

        png, webp = b"\x89PNG\r\n\x1a\n....", b"RIFF....WEBP...."
        with override_settings(MEDIA_ROOT=dossier.name):
            for refuse in (b"<svg onload='alert(1)'/>", png + bytes(1024 * 1024)):
                self.assertTrue(envoyer(refuse).context["form"].errors["logo"])
            self.assertTrue(envoyer(entete="").context["form"].errors["entete"])  # ni logo ni nom : impossible
            self.assertTrue(envoyer(couleur="red;x:y").context["form"].errors["couleur"])
            self.assertEqual(self.client.get(reverse("logo")).status_code, 404)
            envoyer(png)
            envoyer(webp)
            self.assertEqual(len(os.listdir(dossier.name)), 1)  # l'ancien logo est supprimé
            envoyer()  # sans nouveau fichier, le logo reste
            self.client.logout()
            reponse = self.client.get(reverse("logo"))
            self.assertEqual((reponse["Content-Type"], reponse.getvalue()), ("image/webp", webp))
            self.assertContains(self.client.get(reverse("connexion")), "--marque:#e3b23c;--sur-marque:#15201f")
            self.entrer(Utilisateur.objects.get())
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(reverse("logo_retirer"))
            self.assertEqual((os.listdir(dossier.name), Instance.objects.get().logo.name), ([], ""))

            # Icône d'onglet : mêmes contrôles ; sans elle, les icônes fournies.
            def envoyer_icone(contenu):
                return envoyer(favicon=SimpleUploadedFile("x.svg", contenu, "image/svg+xml"))

            self.assertTrue(envoyer_icone(b"<svg onload='alert(1)'/>").context["form"].errors["favicon"])
            self.assertContains(self.client.get(reverse("connexion"), follow=True), 'href="/favicon.svg"')
            envoyer_icone(png)
            envoyer_icone(webp)
            self.assertEqual(len(os.listdir(dossier.name)), 1)
            self.client.logout()
            self.assertEqual(self.client.get(reverse("icone")).getvalue(), webp)
            page = self.client.get(reverse("connexion"))
            self.assertContains(page, f'href="{reverse("icone")}?favicon-')
            self.assertNotContains(page, "/favicon.svg")
            self.entrer(Utilisateur.objects.get())
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(reverse("icone_retirer"))
            self.assertEqual((os.listdir(dossier.name), Instance.objects.get().favicon.name), ([], ""))


class ReglagesTests(Base):
    def test_adresses_des_rubriques_en_anglais(self):
        chemins = [reverse(f"reglages_{cle}") for cle in ("identite", "repertoire", "orgues", "donnees")]
        self.assertEqual(chemins, [f"/settings/{mot}/" for mot in ("branding", "songs", "organs", "data")])

    def test_tous_les_champs_sont_affiches(self):
        """Ces pages placent leurs champs un par un : un réglage oublié ne se verrait nulle part."""
        call_command("create_admin", "chef@exemple.org", "--first-name=Chef", "--last-name=Test", stdout=mock.Mock())
        self.entrer(Utilisateur.objects.get(email="chef@exemple.org"))
        for cle in RUBRIQUES:
            page = self.client.get(reverse(f"reglages_{cle}"))
            for nom in page.context["form"].fields:
                with self.subTest(f"{cle}.{nom}"):
                    self.assertContains(page, f'name="{nom}"')

    def test_accueil_et_recherche(self):
        call_command("create_admin", "chef@exemple.org", "--first-name=Chef", "--last-name=Test", stdout=mock.Mock())
        self.entrer(Utilisateur.objects.get(email="chef@exemple.org"))
        page = self.client.get(reverse("reglages"))
        for cle in RUBRIQUES:
            self.assertContains(page, reverse(f"reglages_{cle}"))
        self.assertContains(page, reverse("reglages_sauvegardes"))
        # Sans accents ni majuscules, et chaque résultat mène à une ancre présente sur sa page.
        self.assertContains(self.client.get(reverse("reglages"), {"q": "FUSEAU horaire"}), reverse("reglages_general") + "#id_fuseau")
        self.assertContains(self.client.get(reverse("reglages"), {"q": "securite"}), reverse("reglages_securite"))
        self.assertContains(self.client.get(reverse("reglages"), {"q": "zzz"}), "Aucun réglage trouvé")
        adresses = {u for lettre in "aeiou" for _l, _p, u in chercher_reglages(Utilisateur.objects.get(email="chef@exemple.org"), lettre) if "#" in u}
        pages = {}
        for adresse in adresses:
            url, ancre = adresse.split("#")
            pages[url] = pages.get(url) or self.client.get(url).content.decode()
            with self.subTest(adresse):
                self.assertIn(f'id="{ancre}"', pages[url])

    def test_mots_cles_caches(self):
        chef = self.compte("chef@exemple.org")
        chef.is_superuser = True
        chef.save()
        for q in ("attribution", "proposition", "volontaire"):
            self.assertIn(reverse("reglages_planning") + "#id_mode_affectation", [u for _l, _p, u in chercher_reglages(chef, q)], q)
        self.assertIn(reverse("reglages_sauvegardes"), [u for _l, _p, u in chercher_reglages(chef, "backup")])
        # Chaque carte et chaque champ a ses mots cachés.
        self.assertEqual([c[0] for c in cartes_reglages(chef) if not mots_cles(c[0])], [])
        champs = [nom for cle in RUBRIQUES for nom in RUBRIQUES[cle][2](instance=Instance.objects.get()).fields]
        champs += ServeurEmailForm(reglage=ReglageEmail()).base_fields
        self.assertEqual([nom for nom in champs if not mots_cles(nom)], [])

    def test_cartes_groupees(self):
        chef = self.compte("chef@exemple.org")
        chef.is_superuser = True
        chef.save()
        self.entrer(chef)
        contexte = self.client.get(reverse("reglages")).context
        rangees = [c[0] for _titre, pages in contexte["groupes"] for c in pages]
        self.assertEqual(sorted(rangees + [contexte["vue"][0], contexte["assistant"][0]]), sorted(c[0] for c in contexte["cartes"]))
        self.assertEqual(contexte["assistant"][1], "Relancer l'assistant de configuration")

    def test_recherche_limitee_aux_droits(self):
        ana = self.compte("ana@exemple.org", "regler_identite")
        self.assertEqual(chercher_reglages(ana, "fuseau"), [])
        self.assertEqual(chercher_reglages(ana, "expéditeur"), [])
        self.assertTrue(chercher_reglages(ana, "logo"))
        self.assertTrue(all(u.startswith(reverse("reglages_identite")) for _l, _p, u in chercher_reglages(ana, "o")))

    def test_une_page_n_efface_pas_les_autres(self):
        Instance.objects.update(sans_confirmation=["retirer_logo"], copie_debug="d@exemple.org", journal_info=9, fuseau="America/Toronto")
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        self.client.post(reverse("reglages_general"), {"langue": "fr", "debut_semaine": 6, "langue_unique": "FR", "zone_aelf": "france"})
        self.assertEqual(Instance.objects.values_list("debut_semaine", "sans_confirmation", "copie_debug", "journal_info", "fuseau").get(), (6, ["retirer_logo"], "d@exemple.org", 9, "America/Toronto"))

    def test_un_droit_par_rubrique(self):
        self.entrer(self.compte("ana@exemple.org", "regler_identite"))
        page = self.client.get(reverse("accueil"))
        self.assertContains(page, reverse("reglages"))
        self.assertEqual(self.client.get(reverse("reglages")).status_code, 200)
        self.assertEqual(self.client.get(reverse("reglages_general")).status_code, 403)
        self.entrer(self.compte("bob@exemple.org"))
        self.assertEqual(self.client.get(reverse("reglages")).status_code, 403)
        self.assertEqual(self.client.post(reverse("logo_retirer")).status_code, 403)
        self.assertEqual(self.client.post(reverse("icone_retirer")).status_code, 403)

    def test_l_ancien_droit_donne_chaque_rubrique(self):
        nouveaux = [permission("regler_identite"), permission("regler_planning")]
        groupe = Group.objects.create(name="Ancien")
        groupe.permissions.add(permission("modifier_instance"))
        compte, sans, membre = self.compte("ana@exemple.org", "modifier_instance"), self.compte("bob@exemple.org"), self.compte("cy@exemple.org", modele="Ancien")
        separer_reglages("default", NOUVEAUX["0007_reglages"])
        self.assertLessEqual(set(nouveaux), set(groupe.permissions.all()))
        self.assertLessEqual(set(nouveaux), set(compte.user_permissions.all()))
        self.assertLessEqual(set(nouveaux), set(membre.user_permissions.all()))
        self.assertFalse(sans.user_permissions.exists())
        separer_reglages("default", NOUVEAUX["0010_repertoire"])
        self.assertIn(permission("regler_repertoire"), groupe.permissions.all())

    def test_confirmations(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance", "gerer_lieux"))
        lieu = Lieu.objects.create(nom="Chapelle")
        self.assertContains(self.client.get(reverse("lieux")), "data-fenetre")
        self.client.post(reverse("reglages_personnes"), {"tri_personnes": "prenom", "debut_semaine": 6, "ecrire_champ": "to", "langue_unique": "FR", "zone_aelf": "france", "langue": "fr", "double_auth": "personne", "journal_niveau": 20, "journal_debug": 1, "journal_info": 2, "journal_warning": 3, "journal_critical": 0, "confirmations": ["retirer_logo"]})
        self.assertNotIn("retirer_logo", Instance.objects.get().sans_confirmation)
        page = self.client.get(reverse("lieux"))
        self.assertNotContains(page, "data-fenetre")
        self.assertContains(page, f'<form method="post" action="{reverse("lieu_supprimer", args=[lieu.pk])}">')

    def test_lieu_qui_en_occupe_un_autre(self):
        self.entrer(self.compte("ana@exemple.org", "gerer_lieux"))
        self.client.post(reverse("lieu_creer"), {"nom": "Église"})
        eglise = Lieu.objects.get()
        adresse = reverse("lieu_modifier", args=[eglise.pk])
        self.assertNotIn("occupe_aussi", self.client.get(adresse).context["form"].fields)  # aucun autre lieu
        crypte = Lieu.objects.create(nom="Crypte")
        self.assertEqual(self.client.post(adresse, {"nom": "Église", "occupe_aussi": [eglise.pk]}).status_code, 200)  # pas lui-même
        self.client.post(adresse, {"nom": "Église", "occupe_aussi": [crypte.pk]})
        self.assertEqual((list(eglise.occupe_aussi.all()), list(crypte.occupe_aussi.all())), ([crypte], []))
        self.assertContains(self.client.get(reverse("lieux")), "Occupe aussi : Crypte")

    def test_semaine_des_nouveaux_comptes(self):
        ana = self.compte("ana@exemple.org")
        Instance.objects.update(debut_semaine=6)
        self.assertEqual((ana.debut_semaine, self.compte("bob@exemple.org").debut_semaine), (0, 6))

    def test_ordre_alphabetique(self):
        for prenom, nom in (("Zoé", "Abel"), ("Élise", "Zola"), ("Bob", "Écart")):
            Utilisateur.objects.create(email=f"{nom}@exemple.org", prenom=prenom, nom=nom)
        self.assertEqual([u.nom for u in trier(Utilisateur.objects.all())], ["Abel", "Écart", "Zola"])
        Instance.objects.update(tri_personnes="prenom")
        self.assertEqual([u.nom for u in trier(Utilisateur.objects.all())], ["Écart", "Zola", "Abel"])

    def test_en_tete_de_connexion(self):
        Instance.objects.update(entete="logo", entete_centre=True)
        self.assertContains(self.client.get(reverse("connexion")), 'class="maison entete-logo centre"')
        Instance.objects.update(connexion_entete="nom")
        self.assertContains(self.client.get(reverse("connexion")), 'class="maison entete-nom"')


class JournalTests(Base):
    def setUp(self):
        super().setUp()
        self.chef = self.entrer(self.compte("chef@exemple.org", "gerer_lieux", "voir_journal", "modifier_instance"))

    def regler(self, niveau):
        Instance.objects.update(journal_niveau=niveau)

    def lignes(self):
        return [(e.niveau, e.action, e.cible, e.detail) for e in Journal.objects.order_by("pk")]

    def test_detail_seulement_en_debug(self):
        self.client.post(reverse("lieu_creer"), {"nom": "Chapelle"})
        self.assertEqual(self.lignes(), [])
        self.regler(Journal.Niveau.DEBUG)
        lieu = Lieu.objects.get(nom="Chapelle")
        self.client.post(reverse("lieu_modifier", args=[lieu.pk]), {"nom": "Crypte"})
        self.assertEqual(self.lignes(), [(10, "Modification : lieu", "Crypte", "nom : Chapelle → Crypte")])
        self.assertEqual(Journal.objects.get().acteur, str(self.chef))

    def test_formulaire_et_tri_envoient_les_noms_lus_par_la_vue(self):
        page = self.client.get(reverse("journal"))
        self.assertContains(page, '<select name="level"')
        self.assertContains(page, "&amp;sort=user")

    def test_suppression_toujours_inscrite(self):
        self.regler(Journal.Niveau.WARNING)
        lieu = Lieu.objects.create(nom="Chapelle")
        self.client.post(reverse("lieu_supprimer", args=[lieu.pk]))
        self.assertEqual(self.lignes(), [(30, "Suppression : lieu", "Chapelle", "")])

    def test_reglages_en_info_et_valeurs_secretes(self):
        jeton = demandeur.set(self.chef)
        self.addCleanup(demandeur.reset, jeton)
        instance = Instance.objects.get()
        instance.nom = "Autre"
        instance.save()
        self.assertEqual(self.lignes(), [(20, "Modification : réglages", "Autre", "nom de l'organisation : LMP → Autre")])
        self.regler(Journal.Niveau.DEBUG)
        self.chef.telephone = "0600000000"
        self.chef.set_password("un-nouveau-mot-de-passe")
        self.chef.save()
        detail = self.lignes()[-1][3]
        self.assertIn("téléphone", detail)
        self.assertIn("mot de passe", detail)
        self.assertNotIn("0600000000", detail)
        self.assertNotIn("pbkdf2", detail)

    def test_filtres_et_tri(self):
        for niveau, action in ((10, "Petit"), (30, "Grave"), (20, "Moyen")):
            Journal.objects.create(niveau=niveau, action=action, acteur="Ana", cible="x")

        def actions(**parametres):
            return [e.action for e in self.client.get(reverse("journal"), parametres).context["page"]]

        self.assertEqual(actions(), ["Moyen", "Grave"])  # rien sous le niveau enregistré, même demandé
        self.assertEqual(actions(level=10), ["Moyen", "Grave"])
        self.assertNotContains(self.client.get(reverse("journal")), ">Debug</option>")
        self.assertEqual(actions(level=30), ["Grave"])
        self.regler(Journal.Niveau.DEBUG)
        self.assertEqual(actions(), ["Moyen", "Grave", "Petit"])
        self.assertEqual(actions(level=20), ["Moyen", "Grave"])
        self.assertEqual(actions(sort="-level"), ["Grave", "Moyen", "Petit"])
        self.assertEqual(actions(q="petit"), ["Petit"])
        self.assertEqual(actions(module="organs"), [])
        self.assertEqual(actions(sort="user__password"), ["Moyen", "Grave", "Petit"])


    def test_conservation_par_niveau(self):
        Instance.objects.update(journal_info=30, journal_critical=0)
        for niveau, age in ((10, 14), (10, 16), (20, 29), (20, 31), (30, 89), (30, 91), (40, 5000)):
            ligne = Journal.objects.create(niveau=niveau, action=f"{niveau}-{age}", acteur="Ana", cible="x")
            Journal.objects.filter(pk=ligne.pk).update(date=timezone.now() - timedelta(days=age))
        purger(Instance.objects.get())
        self.assertEqual(set(Journal.objects.values_list("action", flat=True)), {"10-14", "20-29", "30-89", "40-5000"})

    def test_erreur_et_connexion_bloquee(self):
        self.client.raise_request_exception = False
        with mock.patch("socle.views.Lieu.objects.all", side_effect=ValueError("secret")), self.assertLogs("django.request"):
            self.assertEqual(self.client.get(reverse("lieux")).status_code, 500)
        self.assertEqual(self.lignes(), [(40, "Erreur de l'application", reverse("lieux"), "ValueError")])
        self.client.logout()
        for _essai in range(12):
            self.client.post(reverse("connexion"), {"username": "pirate@exemple.org", "password": "x"})
        self.assertEqual([(n, c) for n, _a, c, _d in self.lignes()[1:]], [(40, "pirate@exemple.org")])


class NotificationTests(Base):
    def setUp(self):
        super().setUp()
        self.ana, self.bob = self.compte("ana@exemple.org"), self.compte("bob@exemple.org")
        self.entrer(self.ana)

    def avis(self, qui=None, **champs):
        Notification.objects.envoyer([Notification(destinataire=qui or self.ana, texte="Essai", **champs)])
        return Notification.objects.order_by("pk").last()

    def agir(self, avis, geste):
        self.client.post(reverse("notification_agir", args=[avis.pk]), {"geste": geste})
        return Notification.objects.filter(pk=avis.pk).first()

    def test_lue_non_lue_supprimer(self):
        avis = self.avis()
        self.assertTrue(self.agir(avis, "lue").lue)
        self.assertFalse(self.agir(avis, "non_lue").lue)
        self.assertIsNone(self.agir(avis, "supprimer"))

    def test_celles_des_autres_sont_hors_de_portee(self):
        avis = self.avis(self.bob)
        self.assertFalse(self.agir(avis, "lue").lue)
        self.assertTrue(self.agir(avis, "supprimer"))
        self.assertEqual(self.client.get(reverse("notification_ouvrir", args=[avis.pk])).status_code, 404)
        self.client.post(reverse("notifications_tout"), {"geste": "supprimer", "jusqua": avis.pk})
        self.assertTrue(Notification.objects.filter(pk=avis.pk).exists())

    def test_tout_s_arrete_a_la_derniere_affichee(self):
        vue, arrivee = self.avis(), self.avis()
        self.client.post(reverse("notifications_tout"), {"geste": "lue", "jusqua": vue.pk})
        self.assertEqual(list(Notification.objects.filter(lue=True)), [vue])
        self.client.post(reverse("notifications_tout"), {"geste": "supprimer", "jusqua": vue.pk})
        self.assertEqual(list(Notification.objects.all()), [arrivee])
        self.client.post(reverse("notifications_tout"), {"geste": "supprimer", "jusqua": "x"})
        self.assertEqual(list(Notification.objects.all()), [arrivee])

    def test_etiquettes(self):
        def etat(**champs):
            etat = self.avis(**champs).etat
            return etat and str(etat[1])

        bientot, loin, hier = (timezone.now() + timedelta(days=n) for n in (1, 30, -1))
        self.assertIsNone(etat())
        self.assertIsNone(etat(echeance=bientot))
        self.assertEqual(etat(importante=True), "Important")
        self.assertEqual(etat(importante=True, echeance=loin), "Important")
        self.assertEqual(etat(importante=True, echeance=bientot), "Urgent")
        self.assertEqual(etat(importante=True, echeance=hier), "Passé")

    def test_genres_choisis_dans_le_profil(self):
        donnees = {"prenom": "Ana", "nom": "Test", "debut_semaine": 0, "notifications": ["presence", "absences"], "urgentes": "on"}
        self.client.post(reverse("profil"), donnees)
        self.ana.refresh_from_db()
        self.assertEqual(self.ana.sans_notifications, ["equipe", "repertoire", "orgues", "recap"])
        self.avis(genre="orgues")
        self.avis(genre="absences")
        self.assertEqual([n.genre for n in Notification.objects.all()], ["absences"])
        demain = timezone.now() + timedelta(days=1)
        self.avis(genre="orgues", importante=True, echeance=demain)  # décoché, mais urgent
        self.avis(genre="orgues", echeance=demain)
        self.assertEqual(Notification.objects.filter(genre="orgues").count(), 1)
        self.client.post(reverse("profil"), donnees | {"urgentes": ""})
        self.ana.refresh_from_db()
        self.avis(genre="orgues", importante=True, echeance=demain)
        self.assertEqual(Notification.objects.filter(genre="orgues").count(), 1)
        self.assertContains(self.client.get(reverse("profil")), "Compte créé le")


class EmailsTests(Base):
    VAL = {"orgue": "Grand orgue", "creneau": "samedi", "usage": "Mariage"}

    def composer(self, cle="orgue_acceptee", **valeurs):
        instance = Instance.objects.get()
        sujet, texte, blocs = composer(cle, instance, self.VAL | valeurs)
        return sujet, texte, rendre(instance, blocs, {})

    def test_lignes_vides_retirees(self):
        _s, texte, _h = self.composer(consignes="")
        self.assertIn("Orgue : Grand orgue", texte)
        self.assertNotIn("Consignes", texte)
        self.assertNotIn("\n\n\n", texte)
        self.assertNotIn("{", texte)  # contact vide : la ligne et son paragraphe disparaissent

    def test_echappement_et_encadre(self):
        _s, _t, html = self.composer(usage="<b>x</b>", consignes="a\n\nb")
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", html)
        self.assertNotIn("<b>x</b>", html)
        self.assertIn("white-space:pre-line", html)

    def test_modele_modifie_puis_vide(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        url = reverse("reglages_emails")
        champs = self.reglages_post()
        self.client.post(url, champs | {"sujet_orgue_recue": "Reçu {orgue}", "texte_orgue_recue": "Bonjour {orgue}"})
        self.assertEqual(Instance.objects.get().emails, {"orgue_recue": {"sujet": "Reçu {orgue}", "texte": "Bonjour {orgue}"}})
        self.assertEqual(self.composer("orgue_recue")[:2], ("Reçu Grand orgue", "Bonjour Grand orgue"))
        self.client.post(url, champs)
        self.assertEqual(Instance.objects.get().emails, {})
        reponse = self.client.post(url, champs | {"texte_orgue_recue": "Bonjour {inconnue} {consignes}"})
        self.assertIn("inconnue", str(reponse.context["form"].errors["texte_orgue_recue"]))
        self.assertEqual(Instance.objects.get().emails, {})

    @avec_mail()
    def test_envoi(self):
        instance = Instance.objects.get()
        instance.orgue_contact = "orgues@exemple.org"
        instance.save()
        self.assertTrue(envoyer("orgue_recue", "a@exemple.org", self.VAL))
        message = mail.outbox[0]
        self.assertEqual((message.to, message.reply_to), (["a@exemple.org"], ["orgues@exemple.org"]))
        self.assertIn("text/html", message.alternatives[0][1])
        self.assertFalse(envoyer("orgue_recue", "", self.VAL))
        with mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=OSError("a@exemple.org")):
            self.assertFalse(envoyer("orgue_recue", "a@exemple.org", self.VAL))
        with avec_mail(""):
            self.assertFalse(envoyer("orgue_recue", "a@exemple.org", self.VAL))

    def test_rendu_d_origine_inchange(self):
        """Avec les réglages d'origine, le HTML est celui d'avant la mise en page commune (fichiers produits par l'ancien code)."""
        instance = Instance(nom="Paroisse d'essai", couleur="#0f4c5c", orgue_contact="orgue@exemple.org")
        valeurs = {"orgue": "Grand orgue", "creneau": "samedi 12 h", "usage": "Mariage <b>", "consignes": "Clé à l'accueil.\nMerci."}
        _s, _t, blocs = composer("orgue_acceptee", instance, valeurs)
        for nom, sources in (("sans_logo", {}), ("avec_logo", {"logo": "cid:logo"})):
            with open(os.path.join(os.path.dirname(__file__), "tests_donnees", f"orgue_acceptee_{nom}.html"), encoding="utf-8") as f:
                self.assertEqual(rendre(instance, blocs, sources), f.read())

    def image(self, genre="PNG", taille=(40, 30)):
        sortie = BytesIO()
        Pil.new("RGB", taille, "red").save(sortie, genre)
        return SimpleUploadedFile("x.png", sortie.getvalue())

    def reglages_post(self, **champs):
        base = {"fond": "#f3f5f5", "logo": "gauche", "logo_taille": "48", "largeur": "600", "bouton": "plein", "arrondi": "on", "accent": ""} | {f"etat_{c}": v for c, v in ETATS.items()} | {f"envoi_{c}": "on" for c in MODELES}
        return base | {f"{c}_{cle}": "" for cle in MODELES for c in ("sujet", "texte")} | champs

    @avec_mail()
    def test_reglages_visuels_et_pied(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        image = ImageMediatheque.objects.create(nom="Logo", fichier="mediatheque/a.png", alt="Un réseau")
        champs = self.reglages_post(
            accent="#7a1f35", bouton="contour", largeur="480", logo="sans", pied="Merci <b>de votre confiance</b>",
            lien_0_libelle="Notre page", lien_0_url="https://exemple.org/?a=1&b=2", lien_0_image=image.pk,
        )
        self.assertEqual(self.client.post(reverse("reglages_emails"), champs).status_code, 302)
        r = reglages(Instance.objects.get())
        self.assertEqual((r["accent"], r["bouton"], r["largeur"], r["logo"]), ("#7a1f35", "contour", 480, "sans"))
        self.assertEqual(r["liens"], [{"libelle": "Notre page", "url": "https://exemple.org/?a=1&b=2", "image": image.pk}])
        html = apercu("orgue_recue", Instance.objects.get())
        self.assertIn("&lt;b&gt;de votre confiance&lt;/b&gt;", html)  # échappé : aucun HTML saisi n'est repris
        self.assertIn("https://exemple.org/?a=1&amp;b=2", html)
        self.assertIn("max-width:480px", html)
        self.assertNotIn("<img class=\"logo\"", html)
        # Texte : le pied y figure aussi, et les messageries reçoivent les images par `cid:`.
        instance = Instance.objects.get()
        self.assertTrue(envoyer("orgue_recue", "a@exemple.org", self.VAL))
        self.assertIn("Merci <b>de votre confiance</b>\nNotre page : https://exemple.org/?a=1&b=2", mail.outbox[0].body)
        # Retour à l'origine, avec confirmation demandée.
        self.assertContains(self.client.get(reverse("reglages_emails")), 'data-confirmer="Rétablir')
        self.client.post(reverse("email_retablir"))
        self.assertEqual(Instance.objects.get().mise_en_page, {})
        self.assertEqual(Instance.objects.get().emails, {})

    def test_couleur_par_etat(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        self.client.post(reverse("reglages_emails"), self.reglages_post(etat_orgue_acceptee="#2c5a3a", etat_orgue_refusee="#7a1f35"))
        instance = Instance.objects.get()
        self.assertEqual(instance.mise_en_page, {"etats": {"orgue_acceptee": "#2c5a3a", "orgue_refusee": "#7a1f35"}})
        self.assertIn("border-left:3px solid #2c5a3a", apercu("orgue_acceptee", instance))
        self.assertIn("border-left:3px solid #7a1f35", apercu("orgue_refusee", instance))
        self.assertIn(f"border-top:4px solid {instance.couleur}", apercu("orgue_refusee", instance))  # le haut garde la couleur de l'instance
        self.assertIn(f"border-left:3px solid {instance.couleur}", apercu("orgue_recue", instance))
        self.client.post(reverse("reglages_emails"), self.reglages_post(etat_orgue_refusee=""))  # la couleur d'accent, choisie exprès
        self.assertIn(f"border-left:3px solid {instance.couleur}", apercu("orgue_refusee", Instance.objects.get()))
        self.client.post(reverse("reglages_emails"), self.reglages_post())
        instance.refresh_from_db()
        self.assertEqual(instance.mise_en_page, {})
        self.assertIn(f"border-left:3px solid {ETATS['orgue_refusee']}", apercu("orgue_refusee", instance))
        reponse = self.client.post(reverse("reglages_emails"), self.reglages_post(etat_orgue_acceptee="red"))
        self.assertIn("etat_orgue_acceptee", reponse.context["form"].errors)
        instance.mise_en_page = {"etats": {"orgue_acceptee": "red;x", "inconnu": "#000000"}}
        self.assertEqual(reglages(instance)["etats"], ETATS)

    def test_valeurs_hors_choix_ramenees_a_l_origine(self):
        instance = Instance(mise_en_page={"largeur": 9999, "accent": "red;x", "fond": "url(x)", "liens": [{"libelle": "x", "url": "javascript:alert(1)"}], "pied": "a" * 999})
        r = reglages(instance)
        self.assertEqual((r["largeur"], r["accent"], r["fond"], r["liens"], len(r["pied"])), (600, "", "#f3f5f5", [], 300))

    def test_adresses_du_pied_de_page(self):
        for bonne in ("https://exemple.org", "http://exemple.org/a?b=1", "mailto:a@exemple.org"):
            self.assertTrue(lien_valide(bonne), bonne)
        for mauvaise in ("javascript:alert(1)", "data:text/html,x", "JAVASCRIPT:x", "ftp://exemple.org", "https://", "https://a b", 'https://a"onclick="x', "mailto:", "//exemple.org", ""):
            self.assertFalse(lien_valide(mauvaise), mauvaise)
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        for url in ("javascript:alert(1)", "data:text/html,x"):
            reponse = self.client.post(reverse("reglages_emails"), self.reglages_post(lien_0_libelle="Piège", lien_0_url=url))
            self.assertIn("Adresse attendue", str(reponse.context["form"].errors["lien_0_url"]))
        reponse = self.client.post(reverse("reglages_emails"), self.reglages_post(lien_1_url="https://exemple.org"))
        self.assertIn("libellé", str(reponse.context["form"].errors["lien_1_libelle"]))
        self.assertEqual(Instance.objects.get().mise_en_page, {})

    def test_mediatheque(self):
        self.entrer(self.compte("bob@exemple.org"))
        self.assertEqual(self.client.get(reverse("mediatheque")).status_code, 403)
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            donnees = {"nom": "Facebook", "alt": "Facebook"}
            for faux in (
                SimpleUploadedFile("a.png", b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"),
                SimpleUploadedFile("a.png", b"\x89PNG\r\n\x1a\nfaux"),
                SimpleUploadedFile("a.svg", b"<svg/>", content_type="image/png"),
                self.image("BMP"),
                self.image(taille=(4001, 10)),
            ):
                reponse = self.client.post(reverse("mediatheque"), donnees | {"fichier": faux})
                self.assertEqual(reponse.status_code, 200)
                self.assertIn("fichier", reponse.context["form"].errors)
            self.assertFalse(ImageMediatheque.objects.exists())
            self.client.post(reverse("mediatheque"), donnees | {"fichier": self.image("JPEG", (1200, 800))})
            image = ImageMediatheque.objects.get()
            contenu = b"".join(self.client.get(reverse("mediatheque_image", args=[image.pk])).streaming_content)
            self.assertEqual(Pil.open(BytesIO(contenu)).format, "PNG")  # réécrit, quel que soit l'original
            self.assertEqual(Pil.open(BytesIO(contenu)).size, (600, 400))
            # Utilisée par le pied de page : suppression refusée, fichier gardé.
            Instance.objects.update(mise_en_page={"liens": [{"libelle": "x", "url": "https://exemple.org", "image": image.pk}]})
            self.client.post(reverse("mediatheque_supprimer", args=[image.pk]))
            self.assertTrue(ImageMediatheque.objects.exists())
            self.assertTrue(image.fichier.storage.exists(image.fichier.name))
            Instance.objects.update(mise_en_page={})
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(reverse("mediatheque_supprimer", args=[image.pk]))
            self.assertFalse(ImageMediatheque.objects.exists())
            self.assertFalse(image.fichier.storage.exists(image.fichier.name))

    @avec_mail()
    def test_images_jointes_en_ligne(self):
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
            self.client.post(reverse("mediatheque"), {"nom": "R", "alt": "R", "fichier": self.image()})
            image = ImageMediatheque.objects.get()
            Instance.objects.update(mise_en_page={"liens": [{"libelle": "R", "url": "https://exemple.org", "image": image.pk}]})
            envoyer("orgue_recue", "a@exemple.org", self.VAL)
            html = mail.outbox[0].alternatives[0][0]
            self.assertIn(f'src="cid:m{image.pk}"', html)
            self.assertEqual(len(mail.outbox[0].attachments), 1)
            self.assertNotIn("http://testserver", html)

    @avec_mail()
    def test_email_de_compte_bouton_adresse_et_texte(self):
        lien = "https://exemple.org/access/abc-123/"
        corps = f"Bonjour,\n\nChoisissez votre mot de passe avec ce lien :\n{lien}"
        envoyer_compte("acces", "a@exemple.org", "Votre accès", corps, lien, "Choisir mon mot de passe")
        message = mail.outbox[0]
        html = message.alternatives[0][0]
        self.assertIn(lien, message.body)
        self.assertIn(f'<a href="{lien}"', html)
        self.assertIn(f"<br>{lien}</p>", html)  # l'adresse reste écrite dessous
        self.assertEqual(html.count(lien), 2)  # le bouton et l'adresse : pas de troisième copie dans le texte

    @avec_mail()
    def test_mise_en_page_en_echec_texte_seul_sans_fuite(self):
        lien = "https://exemple.org/access/jeton-secret/"
        with mock.patch("socle.emails.rendre", side_effect=ValueError(lien)), self.assertLogs("socle.emails", "ERROR") as logs:
            envoyer_compte("code", "ana@exemple.org", "Code", f"Votre code : 123456\n{lien}", lien, "Ouvrir")
        message = mail.outbox[0]
        self.assertEqual(message.alternatives, [])
        self.assertIn(lien, message.body)
        self.assertIn("123456", message.body)
        sortie = "\n".join(logs.output)
        for secret in (lien, "jeton-secret", "123456", "ana@exemple.org"):
            self.assertNotIn(secret, sortie)
        with mock.patch("socle.emails.rendre", side_effect=ValueError), self.assertLogs("socle.emails", "ERROR"):
            self.assertTrue(envoyer("orgue_recue", "a@exemple.org", self.VAL))
        self.assertEqual(mail.outbox[1].alternatives, [])

    LIBRE = '<table width="100%"><tr><td style="padding:8px;color:#222"><p>Entête</p>{contenu}</td></tr></table>'

    def test_html_libre_refus(self):
        self.assertEqual(verifier_html(self.LIBRE), [])
        refuses = {
            "script": "<script>x()</script>{contenu}", "iframe": "<iframe src='https://x.org'></iframe>{contenu}",
            "object": "<object></object>{contenu}", "embed": "<embed>{contenu}", "form": "<form action='/x'>{contenu}</form>",
            "style": "<style>p{}</style>{contenu}", "link": "<link rel=stylesheet href=https://x.org>{contenu}", "meta": "<meta http-equiv=refresh>{contenu}",
            "base": "<base href=https://x.org>{contenu}", "img": "<img src='https://x.org/a.png'>{contenu}",
            "gestionnaire": "<p onclick='x()'>{contenu}</p>", "gestionnaire majuscules": "<p ONMOUSEOVER=x>{contenu}</p>",
            "javascript": "<a href='javascript:x()'>{contenu}</a>", "javascript codé": "<a href='jav&#x61;script:x()'>{contenu}</a>",
            "data": "<a href='data:text/html,x'>{contenu}</a>", "url dans style": "<p style='background:url(https://x.org/a.png)'>{contenu}</p>",
            "position": "<p style='position:fixed;top:0'>{contenu}</p>", "z-index": "<p style='z-index:9'>{contenu}</p>",
            "commentaire": "<!--[if mso]><script>--><p>{contenu}</p>", "balise cassée": "<p <script>x</script>>{contenu}",
        }
        for nom, html in refuses.items():
            self.assertTrue(verifier_html(html), nom)

    def test_html_libre_marqueur(self):
        self.assertTrue(verifier_html("<p>Sans marqueur</p>"))
        self.assertTrue(verifier_html("<p>{contenu}</p><p>{contenu}</p>"))
        self.assertTrue(verifier_html("<p title='{contenu}'>x</p>"))

    def test_html_libre_droit_et_enregistrement(self):
        url = reverse("reglages_emails")
        self.entrer(self.compte("bob@exemple.org", "modifier_instance"))
        self.assertNotContains(self.client.get(url), 'name="html"')
        self.client.post(url, self.reglages_post(html=self.LIBRE))
        self.assertNotIn("html", Instance.objects.get().mise_en_page)  # sans le droit : ignoré
        self.entrer(self.compte("ana@exemple.org", "modifier_instance", "regler_html_email"))
        self.assertContains(self.client.get(url), 'name="html"')
        reponse = self.client.post(url, self.reglages_post(html="<script>x</script>{contenu}"))
        self.assertIn("script", str(reponse.context["form"].errors["html"]))
        self.assertNotIn("html", Instance.objects.get().mise_en_page)
        self.assertEqual(self.client.post(url, self.reglages_post(html=self.LIBRE)).status_code, 302)
        self.assertEqual(Instance.objects.get().mise_en_page["html"], self.LIBRE)
        self.assertTrue(Journal.objects.filter(action="HTML libre des e-mails modifié").exists())
        # un compte sans le droit enregistre sans toucher au HTML libre, et ne l'efface pas en rétablissant
        self.entrer(self.compte("cleo@exemple.org", "modifier_instance"))
        self.client.post(url, self.reglages_post(html="", pied="Pied"))
        self.client.post(reverse("email_retablir"))
        self.assertEqual(Instance.objects.get().mise_en_page, {"html": self.LIBRE})

    def test_html_libre_rendu_apercu_et_secours(self):
        instance = Instance.objects.get()
        instance.mise_en_page = {"html": self.LIBRE, "pied": "Pied visuel"}
        instance.save()
        _s, _t, html = self.composer()
        self.assertIn("Entête", html)
        self.assertIn("Grand orgue", html)
        self.assertNotIn("{contenu}", html)
        self.assertNotIn("Pied visuel", html)
        self.entrer(self.compte("ana@exemple.org", "modifier_instance", "regler_html_email"))
        reponse = self.client.post(reverse("email_apercu", args=["orgue_refusee"]), self.reglages_post(html="<p>Libre saisi</p>{contenu}"))
        self.assertContains(reponse, "Libre saisi")
        self.assertIn("sandbox", reponse["Content-Security-Policy"])
        # invalide en base (modifié à la main) : retour à la mise en page visuelle, puis le rendu qui échoue fait de même
        instance.mise_en_page = {"html": "<script>x</script>{contenu}", "pied": "Pied visuel"}
        instance.save()
        self.assertIn("Pied visuel", self.composer()[2])
        instance.mise_en_page = {"html": self.LIBRE, "pied": "Pied visuel"}
        instance.save()
        vrai = __import__("socle.emails", fromlist=["x"]).render_to_string
        def echec(nom, *a, **k):
            if nom == "socle/_email_contenu.html":
                raise RuntimeError
            return vrai(nom, *a, **k)
        with mock.patch("socle.emails.render_to_string", echec):
            self.assertIn("Pied visuel", self.composer()[2])

    def test_apercu_et_droit(self):
        url = reverse("email_apercu", args=["orgue_refusee"])
        self.entrer(self.compte("bob@exemple.org"))
        self.assertEqual(self.client.post(url, self.reglages_post()).status_code, 403)
        self.assertEqual(self.client.post(reverse("email_essai", args=["orgue_refusee"]), self.reglages_post()).status_code, 403)
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(reverse("email_apercu", args=["x"]), self.reglages_post()).status_code, 404)
        self.assertContains(self.client.post(reverse("email_apercu", args=["code"]), self.reglages_post()), "123456")

    def test_apercu_de_la_saisie(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        avant = (Instance.objects.values_list("emails", "mise_en_page").get(), Journal.objects.count())
        reponse = self.client.post(reverse("email_apercu", args=["orgue_refusee"]), self.reglages_post(
            pied="Pied saisi", texte_orgue_refusee="Texte saisi {orgue}", accent="#7a1f35"))
        self.assertContains(reponse, "Texte saisi Grand orgue (église)")
        self.assertContains(reponse, "Pied saisi")
        self.assertEqual(reponse["X-Frame-Options"], "SAMEORIGIN")
        csp = reponse["Content-Security-Policy"]
        for morceau in ("sandbox;", "default-src 'none'", "img-src data:"):
            self.assertIn(morceau, csp)
        self.assertNotIn("script-src", csp)
        self.assertEqual((Instance.objects.values_list("emails", "mise_en_page").get(), Journal.objects.count()), avant)

    def test_apercu_saisie_invalide(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        reponse = self.client.post(reverse("email_apercu", args=["orgue_refusee"]), self.reglages_post(texte_orgue_refusee="Bonjour {inconnue}"))
        self.assertContains(reponse, "inconnue", status_code=400)
        self.assertNotContains(reponse, "Grand orgue (église)", status_code=400)
        self.assertIn("sandbox", reponse["Content-Security-Policy"])

    @avec_mail()
    def test_essai(self):
        compte = self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        url = reverse("email_essai", args=["orgue_refusee"])
        champs = self.reglages_post(sujet_orgue_refusee="Sujet saisi", texte_orgue_refusee="Texte saisi {orgue}", to="pirate@exemple.org", adresse="pirate@exemple.org")
        avant = Instance.objects.values_list("emails", "mise_en_page").get()
        reponse = self.client.post(url, champs)
        self.assertContains(reponse, "Essai envoyé")
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual((message.to, message.subject), ([compte.email], "[Essai] Sujet saisi"))
        self.assertIn("Texte saisi Grand orgue", message.body)
        self.assertEqual(Instance.objects.values_list("emails", "mise_en_page").get(), avant)
        ligne = Journal.objects.get(action="E-mail d'essai envoyé")
        self.assertNotIn(compte.email, f"{ligne.cible}{ligne.detail}")
        for _i in range(4):
            self.client.post(url, champs)
        self.assertContains(self.client.post(url, champs), "Trop d&#x27;essais")
        self.assertEqual(len(mail.outbox), 5)

    @avec_mail()
    def test_essai_refus(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        url = reverse("email_essai", args=["orgue_refusee"])
        self.assertContains(self.client.post(url, self.reglages_post(texte_orgue_refusee="{inconnue}")), "erreurs")
        with mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=OSError("secret@exemple.org")):
            reponse = self.client.post(url, self.reglages_post())
        self.assertContains(reponse, "L&#x27;envoi a échoué")
        self.assertNotContains(reponse, "secret@exemple.org")
        with avec_mail(""):
            self.assertContains(self.client.post(url, self.reglages_post()), "n&#x27;envoie pas")
        self.assertEqual(len(mail.outbox), 0)

    def test_lien_public_sous_la_case(self):
        self.entrer(self.compte("ana@exemple.org", "regler_orgues"))
        url = reverse("reglages_orgues")
        self.assertNotContains(self.client.get(url), 'class="lien-public"')
        Instance.objects.update(orgue_public=True)
        self.assertContains(self.client.get(url), reverse("demander_orgue"))
        self.assertContains(self.client.get(url), 'class="lien-public"')


SECOURS = "ABCDEFGHJKMN"


class SecretTotpMigrationTests(TransactionTestCase):
    def test_chiffre_puis_dechiffre(self):
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes()))

        def aller(nom):
            MigrationExecutor(connection).migrate([("socle", nom)])
            return MigrationExecutor(connection).loader.project_state([("socle", nom)]).apps

        apps = aller("0042_mineurs")
        compte = apps.get_model("socle", "Utilisateur").objects.create(email="ana@exemple.org", prenom="Ana", nom="A", debut_semaine=0)
        clair = da.secret_neuf()
        apps.get_model("socle", "SecondFacteur").objects.create(utilisateur=compte, secret=clair, jeton="j")
        chiffre = aller("0043_secret_totp_chiffre").get_model("socle", "SecondFacteur").objects.get().secret
        self.assertNotIn(clair, chiffre)
        self.assertEqual(dechiffrer(chiffre), clair)
        self.assertEqual(aller("0042_mineurs").get_model("socle", "SecondFacteur").objects.get().secret, clair)


class DoubleAuthTests(Base):
    def facteur(self, compte, moyen="application"):
        """`moyen` : « application », « email » (sans secret) ou « les deux »."""
        return SecondFacteur.objects.create(
            utilisateur=compte,
            email=moyen != "application",
            secret="" if moyen == "email" else chiffrer(da.secret_neuf()),
            jeton="j",
            secours=[da.empreinte(SECOURS), da.empreinte("ZZZZZZZZZZZZ")],
        )

    def test_secret_en_attente_chiffre_en_session(self):
        self.entrer(self.compte("ana@exemple.org"))
        self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": "application"})
        attente = self.client.session["double_auth_activation"]["secret"]
        self.assertNotContains(self.client.get(reverse("double_auth_confirmer")), attente)
        self.assertEqual(len(dechiffrer(attente)), 32)

    def test_cle_changee(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte)
        secret = dechiffrer(sf.secret)
        with self.settings(SECRET_KEY="neuve", SECRET_KEY_FALLBACKS=[settings.SECRET_KEY]):  # rotation
            self.assertEqual(dechiffrer(sf.secret), secret)
            self.assertEqual(da.controler(compte, sf, {}, SECOURS), "secours")
        with self.settings(SECRET_KEY="neuve", SECRET_KEY_FALLBACKS=[]):
            self.assertIsNone(dechiffrer(sf.secret))
            self.connecter(compte)
            with self.assertLogs("socle.double_auth", "ERROR"):
                reponse = self.client.post(reverse("verification"), {"code": da.code_courant(secret)}, follow=True)
            self.assertContains(reponse, "Code incorrect")
            self.assertNotIn("_auth_user_id", self.client.session)

    def connecter(self, compte, client=None, **extra):
        return (client or self.client).post(reverse("connexion"), {"username": compte.email, "password": MDP, **extra})

    def verifier(self, code, client=None, **extra):
        return (client or self.client).post(reverse("verification"), {"code": code, **extra})

    def connecte(self, client=None):
        return "_auth_user_id" in (client or self.client).session

    def journal_complet(self):
        return " ".join(f"{j.acteur} {j.action} {j.cible} {j.detail}" for j in Journal.objects.all())

    def test_vecteurs_rfc_6238(self):
        secret = base64.b32encode(b"12345678901234567890").decode()
        for instant, attendu in [(59, "287082"), (1111111109, "081804"), (1111111111, "050471"), (1234567890, "005924"), (2000000000, "279037")]:
            self.assertEqual(da.code_courant(secret, instant), attendu)

    def test_sans_second_facteur_rien_ne_change(self):
        compte = self.compte("ana@exemple.org")
        self.assertRedirects(self.connecter(compte), reverse("accueil"))

    def test_application(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte)
        self.assertRedirects(self.connecter(compte, next=reverse("profil")), reverse("verification"))
        self.assertFalse(self.connecte())
        self.assertEqual(self.client.get(reverse("accueil")).status_code, 302)  # entre les deux étapes
        code = da.code_courant(dechiffrer(sf.secret))
        self.assertRedirects(self.verifier(code), reverse("profil"), fetch_redirect_response=False)
        self.assertTrue(self.connecte())
        # Rejeu : le même code ne sert pas deux fois.
        autre = Client()
        self.connecter(compte, autre)
        self.assertEqual(self.verifier(code, autre).status_code, 302)
        self.assertFalse(self.connecte(autre))

    def test_code_faux_et_expiration_de_l_attente(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte)
        self.connecter(compte)
        self.verifier("000000" if da.code_courant(dechiffrer(sf.secret)) != "000000" else "111111")
        self.assertFalse(self.connecte())
        session = self.client.session
        session["double_auth"]["t"] -= 11 * 60
        session.save()
        self.assertRedirects(self.verifier(da.code_courant(dechiffrer(sf.secret))), reverse("connexion"))
        self.assertFalse(self.connecte())

    def test_mot_de_passe_change_entre_les_deux_etapes(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte)
        self.connecter(compte)
        compte.set_password("autre-mot-de-passe-1")
        compte.save()
        self.verifier(da.code_courant(dechiffrer(sf.secret)))
        self.assertFalse(self.connecte())

    def test_next_externe_refuse(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte)
        self.connecter(compte, next="https://pirate.example/")
        reponse = self.verifier(da.code_courant(dechiffrer(sf.secret)))
        self.assertRedirects(reponse, reverse("accueil"))

    def test_blocage_par_compte_entre_sessions(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte)
        self.connecter(compte)
        for _ in range(10):
            self.verifier("abc")
        self.assertTrue(Journal.objects.filter(action__contains="bloquée", niveau=Journal.Niveau.WARNING).exists())
        autre = Client()
        self.connecter(compte, autre)  # le mot de passe juste ne remet rien à zéro
        self.verifier(da.code_courant(dechiffrer(sf.secret)), autre)
        self.assertFalse(self.connecte(autre))

    def epuiser(self, compte):
        """30 codes refusés, par séries de 10 ; le blocage de 5 minutes est levé entre deux, comme s'il avait expiré."""
        for _serie in range(3):
            self.connecter(compte)
            for _essai in range(10):
                self.verifier("abc")
            cache.delete(da.cle_essais(compte))

    @avec_mail()
    def test_plafond_journalier(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte)
        self.connecter(compte)
        for _essai in range(9):
            self.verifier("abc")
        self.assertIn("double_auth", self.client.session)
        with self.captureOnCommitCallbacks(execute=True):
            reponse = self.client.post(reverse("verification"), {"code": "abc"}, follow=True)
        self.assertContains(reponse, "quelques minutes")
        self.assertNotIn("double_auth", self.client.session)
        self.assertEqual([m.to for m in mail.outbox], [[compte.email]])
        cache.delete(da.cle_essais(compte))
        with self.captureOnCommitCallbacks(execute=True):
            self.epuiser(compte)
        self.assertEqual(len(mail.outbox), 1)  # une seule fois par période
        self.assertTrue(Journal.objects.filter(action__contains="24 heures").exists())
        reponse = self.client.post(reverse("connexion"), {"username": compte.email, "password": MDP}, follow=True)
        self.assertContains(reponse, "24 heures")
        self.assertNotIn("double_auth", self.client.session)
        self.verifier(da.code_courant(dechiffrer(sf.secret)))
        self.assertFalse(self.connecte())
        # Un nouveau mot de passe (lien reçu par e-mail) lève le blocage.
        compte.set_password(MDP)
        compte.save()
        self.connecter(compte)
        self.verifier(da.code_courant(dechiffrer(sf.secret)))
        self.assertTrue(self.connecte())

    def test_retrait_par_un_responsable_leve_le_blocage(self):
        cible = self.compte("ana@exemple.org")
        self.facteur(cible)
        self.epuiser(cible)
        self.assertTrue(da.bloque(da.cle_essais(cible)))
        chef = self.compte("chef@exemple.org")
        Utilisateur.objects.filter(pk=chef.pk).update(is_superuser=True)
        self.entrer(chef)
        self.client.post(reverse("double_auth_retirer", args=[cible.pk]))
        self.assertFalse(da.bloque(da.cle_essais(cible)))

    @avec_mail()
    def test_email_et_lien_magique(self):
        compte = self.compte("ana@exemple.org")
        self.facteur(compte, "email")
        self.connecter(compte)
        corps = mail.outbox[0].body
        code = re.search(r"\?code=(\d{6})", corps)[1]
        self.assertIn("http://localhost:8000/login/verify/?code=" + code, corps)
        reponse = self.client.get(reverse("verification") + "?code=" + code)
        self.assertContains(reponse, f'value="{code}"')
        self.assertFalse(self.connecte())  # un simple GET ne connecte jamais
        # Un autre navigateur n'a pas de connexion en cours.
        self.assertRedirects(Client().get(reverse("verification") + "?code=" + code), reverse("connexion"))
        self.verifier(code)
        self.assertTrue(self.connecte())
        autre = Client()  # un code ne sert qu'une fois
        self.connecter(compte, autre)
        self.verifier(code, autre)
        self.assertFalse(self.connecte(autre))

    @avec_mail()
    def test_email_expire_et_renvoi(self):
        compte = self.compte("ana@exemple.org")
        self.facteur(compte, "email")
        self.connecter(compte)
        premier = re.search(r"\?code=(\d{6})", mail.outbox[0].body)[1]
        self.client.post(reverse("verification"), {"renvoyer": "1"})
        self.assertEqual(len(mail.outbox), 1)  # une minute d'attente
        session = self.client.session
        session["double_auth"]["envoi"] -= 61
        session["double_auth"]["code"]["t"] -= 11 * 60
        session.save()
        self.verifier(premier)
        self.assertFalse(self.connecte())
        self.client.post(reverse("verification"), {"renvoyer": "1"})
        self.assertEqual(len(mail.outbox), 2)

    @avec_mail()
    def test_email_echec_smtp_et_secours(self):
        compte = self.compte("ana@exemple.org")
        self.facteur(compte, "email")
        with mock.patch("socle.double_auth.envoyer_compte", side_effect=OSError):
            self.connecter(compte)
        self.assertContains(self.client.get(reverse("verification")), "L&#x27;envoi a échoué")
        self.verifier("abcd-efgh-jkmn")
        self.assertTrue(self.connecte())

    def test_email_sans_smtp(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        reponse = self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": "email"})
        self.assertContains(reponse, "Sélectionnez un choix valide")
        self.assertFalse(SecondFacteur.objects.exists())

    def test_secours_un_seul_usage(self):
        compte = self.compte("ana@exemple.org")
        self.facteur(compte)
        self.connecter(compte)
        reponse = self.verifier("abcd-efgh-jkmn")
        reponse = self.client.get(reponse.url)
        self.assertContains(reponse, "il vous en reste 1")
        self.assertTrue(Journal.objects.filter(action__contains="secours utilisé", niveau=Journal.Niveau.WARNING).exists())
        autre = Client()
        self.connecter(compte, autre)
        self.verifier("abcd-efgh-jkmn", autre)
        self.assertFalse(self.connecte(autre))

    @avec_mail()
    def test_secours_non_cites_avant_le_clic(self):
        compte = self.compte("ana@exemple.org")
        self.facteur(compte, "email")
        self.connecter(compte)
        with mock.patch("socle.double_auth.envoyer_compte", side_effect=OSError):
            self.client.post(reverse("verification"), {"renvoyer": "1", "code": ""})
        self.assertNotContains(self.client.get(reverse("verification")), "secours")
        self.assertContains(self.client.get(reverse("verification") + "?other=1"), "Utiliser un code de secours")
        self.assertContains(self.client.get(reverse("verification")), "Je n'ai pas accès à ce moyen")
        self.assertContains(self.client.get(reverse("verification") + "?backup=1"), "Code de secours")

    @avec_mail()
    def test_autre_moyen_propose_seulement_s_il_est_actif(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte, "application")
        self.connecter(compte)
        self.assertNotContains(self.client.get(reverse("verification") + "?other=1"), "par e-mail")
        sf.email = True
        sf.save()
        self.assertContains(self.client.get(reverse("verification") + "?other=1"), "par e-mail")

    def test_dates_posees_et_videes(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        sf = self.facteur(compte, "les deux")
        self.assertNotContains(self.client.get(reverse("double_auth")), "activé depuis")  # activé avant la migration
        sf.email_depuis = sf.application_depuis = timezone.now()
        sf.application_nom = "Téléphone <b>perso</b>"
        sf.save()
        reponse = self.client.get(reverse("double_auth"))
        self.assertContains(reponse, "activé depuis le", count=2)
        self.assertContains(reponse, "Téléphone &lt;b&gt;perso&lt;/b&gt;")
        self.client.post(reverse("double_auth_retirer_application"), {"mot_de_passe": MDP})
        sf.refresh_from_db()
        self.assertIsNone(sf.application_depuis)
        self.assertEqual(sf.application_nom, "")
        self.assertIsNotNone(sf.email_depuis)

    def test_dates_a_l_activation(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        etat = {"moyen": da.APPLICATION, "t": time.time(), "secret": chiffrer(da.secret_neuf())}
        session = self.client.session
        session["double_auth_activation"] = etat
        session.save()
        self.client.post(reverse("double_auth_confirmer"), {"code": da.code_courant(dechiffrer(etat["secret"]))})
        sf = SecondFacteur.objects.get(utilisateur=compte)
        self.assertIsNotNone(sf.application_depuis)
        self.assertIsNone(sf.email_depuis)

    def test_nom_de_l_application(self):
        ana, bob = self.compte("ana@exemple.org"), self.compte("bob@exemple.org")
        self.facteur(ana)
        sf_bob = self.facteur(bob)
        self.entrer(ana)
        self.assertEqual(self.client.get(reverse("double_auth_nom")).status_code, 405)
        self.client.post(reverse("double_auth_nom"), {"nom": "  " + "x" * 60})
        self.assertEqual(SecondFacteur.objects.get(utilisateur=ana).application_nom, "x" * 40)
        sf_bob.refresh_from_db()
        self.assertEqual(sf_bob.application_nom, "")

    def test_kit_sans_numero_et_avec_copie(self):
        self.entrer(self.compte("ana@exemple.org"))
        reponse = self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": "application"})
        secret = dechiffrer(self.client.session["double_auth_activation"]["secret"])
        kit = self.client.post(reverse("double_auth_confirmer"), {"code": da.code_courant(secret)})
        self.assertNotContains(kit, "<ol")
        self.assertContains(kit, 'data-copier="#codes"')
        self.assertContains(kit, 'id="copie" role="status"')

    def test_appareil_memorise(self):
        compte, autre = self.compte("ana@exemple.org"), self.compte("bob@exemple.org")
        sf, sf2 = self.facteur(compte), self.facteur(autre)
        self.connecter(compte)
        reponse = self.verifier(da.code_courant(dechiffrer(sf.secret)), souvenir="on")
        cookie = reponse.cookies[f"appareil_{compte.pk}"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(cookie["max-age"], 30 * 86400)
        connu = Client()
        connu.cookies[cookie.key] = cookie.value
        self.assertRedirects(self.connecter(compte, connu), reverse("accueil"))
        # Le cookie d'un compte ne vaut rien pour un autre, ni après un changement de mot de passe ou « Oublier ».
        faux = Client()
        faux.cookies[f"appareil_{autre.pk}"] = cookie.value
        self.assertRedirects(self.connecter(autre, faux), reverse("verification"))
        vieux = Client()
        vieux.cookies[cookie.key] = cookie.value
        with mock.patch.object(da, "APPAREIL", timedelta(seconds=-1)):
            self.assertRedirects(self.connecter(compte, vieux), reverse("verification"))
        connu.logout()
        self.entrer(compte)
        self.client.post(reverse("double_auth_oublier"))
        self.assertRedirects(self.connecter(compte, connu), reverse("verification"))

    def test_appareil_invalide_par_mot_de_passe(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte)
        reponse = HttpResponse()
        da.memoriser(reponse, compte, sf)
        connu = Client()
        connu.cookies[f"appareil_{compte.pk}"] = reponse.cookies[f"appareil_{compte.pk}"].value
        self.assertRedirects(self.connecter(compte, connu), reverse("accueil"))
        compte.set_password("autre-mot-de-passe-1")
        compte.save()
        reponse = connu.post(reverse("connexion"), {"username": compte.email, "password": "autre-mot-de-passe-1"})
        self.assertRedirects(reponse, reverse("verification"))

    def test_activation_application_et_kit(self):
        self.enterContext(patch("time.time", return_value=time.time()))  # le code à 6 chiffres change toutes les 30 s
        compte = self.entrer(self.compte("ana@exemple.org"))
        self.assertContains(self.client.post(reverse("double_auth_activer"), {"mot_de_passe": "faux", "moyen": "application"}), "Mot de passe incorrect")
        self.assertRedirects(
            self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": "application"}), reverse("double_auth_confirmer")
        )
        self.assertFalse(SecondFacteur.objects.exists())  # pas avant un code juste
        reponse = self.client.get(reverse("double_auth_confirmer"))
        self.assertContains(reponse, "<svg")
        secret = dechiffrer(self.client.session["double_auth_activation"]["secret"])
        self.assertContains(reponse, secret)
        self.assertContains(self.client.post(reverse("double_auth_confirmer"), {"code": "abc"}), "Code incorrect")
        reponse = self.client.post(reverse("double_auth_confirmer"), {"code": da.code_courant(secret)})
        self.assertIn("no-store", reponse["Cache-Control"])
        codes = re.findall(r"<code>([A-Z0-9-]{14})</code>", reponse.content.decode())
        self.assertEqual(len(set(codes)), 10)
        sf = SecondFacteur.objects.get()
        self.assertEqual(dechiffrer(sf.secret), secret)
        self.assertNotIn(secret, sf.secret)
        self.assertNotIn(codes[0].replace("-", ""), str(sf.secours))
        tout = self.journal_complet()
        self.assertIn("activée", tout)
        for secret_ in [secret, sf.jeton, *codes, *sf.secours, *(c.replace("-", "") for c in codes)]:
            self.assertNotIn(secret_, tout)
        self.assertNotIn(codes[0], str(dict(self.client.session)))
        # Le code déjà servi à l'activation ne sert plus à la connexion.
        autre = Client()
        self.connecter(compte, autre)
        self.verifier(da.code_courant(secret), autre)
        self.assertFalse(self.connecte(autre))

    @avec_mail()
    def test_activation_par_email(self):
        self.entrer(self.compte("ana@exemple.org"))
        self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": "email"})
        code = re.search(r"\?code=(\d{6})", mail.outbox[0].body)[1]
        self.client.post(reverse("double_auth_confirmer"), {"code": code})
        sf = SecondFacteur.objects.get()
        self.assertTrue(sf.email)
        self.assertEqual(sf.secret, "")

    def test_regenerer_changer_desactiver_exigent_le_mot_de_passe(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        sf = self.facteur(compte)
        avant = list(sf.secours)
        self.client.post(reverse("double_auth_codes"), {"mot_de_passe": "faux"})
        self.client.post(reverse("double_auth_retirer_application"), {"mot_de_passe": "faux"})
        sf.refresh_from_db()
        self.assertEqual(sf.secours, avant)
        self.client.post(reverse("double_auth_codes"), {"mot_de_passe": MDP})
        sf.refresh_from_db()
        self.assertNotEqual(sf.secours, avant)
        self.assertNotEqual(sf.jeton, "j")
        self.client.post(reverse("double_auth_retirer_application"), {"mot_de_passe": MDP})
        self.assertFalse(SecondFacteur.objects.exists())
        self.assertIn("désactivée", self.journal_complet())

    def test_mot_de_passe_limite_d_essais(self):
        self.entrer(self.compte("ana@exemple.org"))
        for _ in range(10):
            self.client.post(reverse("double_auth_activer"), {"mot_de_passe": "faux", "moyen": "application"})
        reponse = self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": "application"})
        self.assertContains(reponse, "Trop d&#x27;essais")

    def test_desactivation_refusee_si_obligatoire(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        self.facteur(compte)
        Instance.objects.update(double_auth="tous")
        self.client.post(reverse("double_auth_retirer_application"), {"mot_de_passe": MDP})
        self.assertTrue(SecondFacteur.objects.exists())

    def test_obligation_et_delai(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        self.assertEqual(self.client.get(reverse("accueil")).status_code, 200)
        self.assertIsNone(Utilisateur.objects.get().double_auth_depuis)
        Instance.objects.update(double_auth="tous")
        self.assertContains(self.client.get(reverse("accueil")), "sera obligatoire à partir du")
        self.assertIsNotNone(Utilisateur.objects.get().double_auth_depuis)
        Utilisateur.objects.update(double_auth_depuis=timezone.now() - timedelta(days=13))
        self.assertEqual(self.client.get(reverse("profil")).status_code, 200)
        Utilisateur.objects.update(double_auth_depuis=timezone.now() - timedelta(days=15))
        self.assertRedirects(self.client.get(reverse("profil")), reverse("double_auth_activer"))
        for page in ("double_auth_activer", "double_auth"):
            self.assertEqual(self.client.get(reverse(page)).status_code, 200)
        self.assertEqual(self.client.get(reverse("logo")).status_code, 404)  # pas renvoyé
        self.client.post(reverse("deconnexion"))
        self.assertFalse(self.connecte())
        # Obligation levée : la date s'efface.
        self.entrer(compte)
        Instance.objects.update(double_auth="personne")
        self.client.get(reverse("accueil"))
        self.assertIsNone(Utilisateur.objects.get().double_auth_depuis)

    def test_obligation_administrateurs_et_activation(self):
        simple = self.compte("ana@exemple.org")
        admin = self.compte("chef@exemple.org", "modifier_instance", "attribuer_droits")  # des droits, sans être administrateur
        Instance.objects.update(double_auth="administrateurs")
        self.entrer(simple)
        self.client.get(reverse("accueil"))
        self.assertIsNone(Utilisateur.objects.get(pk=simple.pk).double_auth_depuis)
        self.entrer(admin)
        self.client.get(reverse("accueil"))
        self.assertIsNone(Utilisateur.objects.get(pk=admin.pk).double_auth_depuis)
        Utilisateur.objects.filter(pk=admin.pk).update(is_superuser=True)
        self.client.get(reverse("accueil"))
        self.assertIsNotNone(Utilisateur.objects.get(pk=admin.pk).double_auth_depuis)
        self.facteur(admin, "application")
        self.client.get(reverse("accueil"))
        self.assertIsNone(Utilisateur.objects.get(pk=admin.pk).double_auth_depuis)

    def test_retrait_par_un_administrateur(self):
        cible = self.compte("ana@exemple.org")
        self.facteur(cible)
        url = reverse("double_auth_retirer", args=[cible.pk])
        self.entrer(self.compte("simple@exemple.org", "voir_utilisateurs"))
        self.assertEqual(self.client.post(url).status_code, 403)
        chef = self.entrer(self.compte("chef@exemple.org", "attribuer_droits", "voir_utilisateurs"))
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertContains(self.client.get(reverse("utilisateur_voir", args=[cible.pk])), "Retirer la double authentification")
        self.client.post(url)
        self.assertFalse(SecondFacteur.objects.exists())
        self.assertTrue(Journal.objects.filter(action__contains="retirée", niveau=Journal.Niveau.WARNING).exists())
        # Ni sur son propre compte, ni sur un compte aux droits supérieurs.
        self.facteur(chef)
        self.assertEqual(self.client.post(reverse("double_auth_retirer", args=[chef.pk])).status_code, 403)
        puissant = self.compte("puissant@exemple.org", "gerer_modeles")
        self.facteur(puissant)
        self.assertEqual(self.client.post(reverse("double_auth_retirer", args=[puissant.pk])).status_code, 403)

    def test_commande_de_depannage(self):
        compte = self.compte("chef@exemple.org")
        self.facteur(compte)
        call_command("create_admin", "chef@exemple.org", "--first-name=Chef", "--last-name=Test", stdout=mock.Mock())
        self.assertTrue(SecondFacteur.objects.exists())
        call_command("create_admin", "chef@exemple.org", "--remove-two-factor", "--first-name=Chef", "--last-name=Test", stdout=mock.Mock())
        self.assertFalse(SecondFacteur.objects.exists())

    def test_commande_sans_nom_ni_prenom_puis_page_d_identite(self):
        call_command("create_admin", "neuf@exemple.org", stdout=mock.Mock())
        compte = Utilisateur.objects.get(email="neuf@exemple.org")
        self.assertEqual((compte.nom, compte.prenom), ("", ""))
        self.entrer(compte)
        self.assertRedirects(self.client.get(reverse("accueil")), reverse("identite") + "?next=/", fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("identite")).status_code, 200)
        self.assertEqual(self.client.get(reverse("deconnexion")).status_code, 405)  # non redirigée vers l'identité
        compte.nom, compte.prenom = "NOM", "prénom"  # ancienne valeur par défaut
        compte.save()
        reponse = self.client.post(reverse("identite"), {"prenom": "prénom", "nom": "NOM"})
        self.assertContains(reponse, "Indiquez votre vrai nom")
        self.client.post(reverse("identite"), {"prenom": "Marie", "nom": "Durand"})
        self.assertEqual(self.client.get(reverse("accueil")).status_code, 200)
        # En https, jamais de retour vers le même site en clair.
        reponse = self.client.post(reverse("identite") + "?next=http://testserver/x", {"prenom": "Marie", "nom": "Durand"}, secure=True)
        self.assertRedirects(reponse, reverse("accueil"), fetch_redirect_response=False)

    def test_mot_de_passe_vide_ne_remet_pas_le_compteur_a_zero(self):
        compte = self.compte("ana@exemple.org")
        for mdp in ["faux"] * 9 + ["", "faux"]:
            self.client.post(reverse("connexion"), {"username": compte.email, "password": mdp})
        self.assertContains(self.connecter(compte), "Trop d&#x27;essais")
        self.assertFalse(self.connecte())

    def test_changement_de_mot_de_passe_limite_d_essais(self):
        compte = self.compte("ana@exemple.org")
        self.client.force_login(compte)
        nouveau = {"new_password1": "autre-mot-de-passe-1", "new_password2": "autre-mot-de-passe-1"}
        for _ in range(10):
            self.client.post(reverse("password_change"), {"old_password": "faux", **nouveau})
        self.assertContains(self.client.post(reverse("password_change"), {"old_password": MDP, **nouveau}), "Trop d&#x27;essais")

    def test_changer_l_email_ne_detourne_pas_les_codes(self):
        cible = self.compte("ana@exemple.org")
        self.facteur(cible, "email")
        champs = {"prenom": "Ana", "nom": "Test", "couleur": "#0f4c5c", "email": "pirate@exemple.org"}
        for droits, qui, attendu in [
            (["modifier_utilisateur"], "bob@exemple.org", "ana@exemple.org"),
            (["modifier_utilisateur", "attribuer_droits"], "eve@exemple.org", "pirate@exemple.org"),
        ]:
            self.client.force_login(self.compte(qui, *droits))
            self.client.post(reverse("utilisateur_modifier", args=[cible.pk]), champs)
            cible.refresh_from_db()
            self.assertEqual(cible.email, attendu)
        soi = self.compte("zoe@exemple.org", "modifier_utilisateur", "attribuer_droits")
        self.facteur(soi, "email")
        self.client.force_login(soi)
        self.client.post(reverse("utilisateur_modifier", args=[soi.pk]), champs | {"email": "z2@exemple.org"})
        soi.refresh_from_db()
        self.assertEqual(soi.email, "zoe@exemple.org")

    @avec_mail()
    def test_avis_a_l_ancienne_adresse(self):
        ana = self.compte("ana@exemple.org")
        champs = {"prenom": "Ana", "nom": "Test", "couleur": "#0f4c5c"}
        admin = self.compte("chef@exemple.org")
        Utilisateur.objects.filter(pk=admin.pk).update(is_superuser=True)

        def changer(qui, cible, email):
            mail.outbox.clear()
            self.client.force_login(Utilisateur.objects.get(pk=qui.pk))
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(reverse("utilisateur_modifier", args=[cible.pk]), champs | {"email": email})
            self.assertEqual(Utilisateur.objects.get(pk=cible.pk).email, email)
            return [m.to for m in mail.outbox]

        gestion = self.compte("bob@exemple.org", "modifier_utilisateur")
        self.assertEqual(changer(gestion, ana, "ana2@exemple.org"), [["ana@exemple.org"]])
        self.assertNotIn("ana2@", mail.outbox[0].body)
        self.assertEqual(changer(admin, ana, "ana3@exemple.org"), [])
        self.assertEqual(changer(admin, admin, "chef2@exemple.org"), [["chef@exemple.org"]])
        with patch("socle.double_auth.envoyer_compte", side_effect=OSError):
            self.assertEqual(changer(gestion, ana, "ana4@exemple.org"), [])

    def test_kit_sans_rappel_d_obligation(self):
        compte = self.compte("ana@exemple.org")
        Instance.objects.update(double_auth="tous")
        self.client.force_login(compte)
        self.assertContains(self.client.get(reverse("double_auth")), "sera obligatoire")
        self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": "application"})
        secret = dechiffrer(self.client.session["double_auth_activation"]["secret"])
        kit = self.client.post(reverse("double_auth_confirmer"), {"code": da.code_courant(secret)})
        self.assertContains(kit, "Codes de secours de")
        self.assertNotContains(kit, "sera obligatoire")

    def test_delai_passe_pas_de_retrait_pour_autrui(self):
        cible = self.compte("ana@exemple.org")
        self.facteur(cible)
        Instance.objects.update(double_auth="tous")
        chef = self.compte("bob@exemple.org", "attribuer_droits")
        Utilisateur.objects.filter(pk=chef.pk).update(double_auth_depuis=timezone.now() - timedelta(days=15))
        self.client.force_login(chef)
        self.assertRedirects(self.client.post(reverse("double_auth_retirer", args=[cible.pk])), reverse("double_auth_activer"))
        self.assertTrue(SecondFacteur.objects.filter(utilisateur=cible).exists())


    # Deux moyens, avertissements, sessions

    def ajouter(self, moyen):
        """Ajoute un moyen au compte connecté, en passant par les pages ; renvoie la réponse de confirmation."""
        self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": moyen})
        if moyen == "email":
            code = re.search(r"\?code=(\d{6})", mail.outbox[-1].body)[1]
        else:
            code = da.code_courant(dechiffrer(self.client.session["double_auth_activation"]["secret"]))
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("double_auth_confirmer"), {"code": code})

    @avec_mail()
    def test_les_deux_moyens_un_seul_code_suffit(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte, "les deux")
        self.connecter(compte)
        self.assertEqual(mail.outbox, [])  # l'application d'abord : pas d'e-mail d'office
        self.assertContains(self.client.get(reverse("verification")), "Recevoir un code par e-mail")
        self.client.post(reverse("verification"), {"renvoyer": "1"})
        code = re.search(r"\?code=(\d{6})", mail.outbox[0].body)[1]
        self.verifier(code)
        self.assertTrue(self.connecte())
        autre = Client()  # l'application marche aussi
        self.connecter(compte, autre)
        self.verifier(da.code_courant(dechiffrer(sf.secret)), autre)
        self.assertTrue(self.connecte(autre))

    @avec_mail()
    def test_moyen_non_actif_jamais_accepte(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte)  # application seule
        self.connecter(compte)
        session = self.client.session
        session["double_auth"]["code"] = {"h": da.empreinte(f"{compte.pk}:123456"), "t": time.time()}
        session.save()
        self.verifier("123456")
        self.assertFalse(self.connecte())
        self.assertNotContains(self.client.get(reverse("verification")), "Renvoyer")
        # E-mail seul : le code d'une application (secret resté en base) ne vaut rien.
        SecondFacteur.objects.update(email=True, secret="")
        autre = Client()
        self.connecter(compte, autre)
        self.verifier(da.code_courant(dechiffrer(sf.secret)), autre)
        self.assertFalse(self.connecte(autre))

    def test_premier_moyen_cree_le_kit_et_ferme_les_autres_sessions(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        autre = Client()
        autre.force_login(compte)
        self.assertEqual(autre.get(reverse("accueil")).status_code, 200)
        reponse = self.ajouter("application")
        self.assertContains(reponse, "Codes de secours de")
        self.assertEqual(autre.get(reverse("accueil")).status_code, 302)
        self.assertEqual(self.client.get(reverse("accueil")).status_code, 200)
        self.assertNotIn("jeton_session", self.journal_complet())

    @avec_mail()
    def test_second_moyen_sans_nouveau_kit_et_avertissement(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        sf = self.facteur(compte)
        avant, jeton = list(sf.secours), sf.jeton
        autre = Client()
        autre.force_login(compte)
        reponse = self.ajouter("email")
        self.assertRedirects(reponse, reverse("double_auth"))
        sf.refresh_from_db()
        self.assertTrue(sf.email and sf.application)
        self.assertEqual((sf.secours, sf.jeton), (avant, jeton))
        self.assertEqual(autre.get(reverse("accueil")).status_code, 302)
        self.assertEqual(self.client.get(reverse("accueil")).status_code, 200)
        message = mail.outbox[-1]
        self.assertEqual(message.to, [compte.email])
        self.assertIn("ajouté", message.body)
        self.assertNotRegex(message.body, r"\d{6}|" + dechiffrer(sf.secret))
        # Le même moyen deux fois : refusé.
        self.assertContains(self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": "email"}), "déjà actif")

    def test_remplacer_l_application(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        sf = self.facteur(compte)
        ancien = sf.secret
        avant = list(sf.secours)
        self.assertRedirects(self.ajouter("application"), reverse("double_auth"))
        sf.refresh_from_db()
        self.assertNotEqual(sf.secret, ancien)
        self.assertEqual(sf.secours, avant)
        self.assertIn("changé", self.journal_complet())

    def test_pas_d_avertissement_sans_smtp(self):
        self.entrer(self.compte("ana@exemple.org"))
        self.ajouter("application")
        self.assertEqual(mail.outbox, [])

    @avec_mail()
    def test_avertissement_qui_echoue_ne_bloque_rien(self):
        self.entrer(self.compte("ana@exemple.org"))
        with mock.patch("socle.double_auth.envoyer_compte", side_effect=OSError), self.assertLogs("socle.double_auth", "ERROR"):
            reponse = self.ajouter("application")
        self.assertContains(reponse, "Codes de secours de")
        self.assertTrue(SecondFacteur.objects.exists())

    @avec_mail()
    def test_avertissements_retrait_codes_et_administrateur(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        self.facteur(compte, "les deux")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("double_auth_retirer_email"), {"mot_de_passe": MDP})
            self.client.post(reverse("double_auth_codes"), {"mot_de_passe": MDP})
            self.client.post(reverse("double_auth_retirer_application"), {"mot_de_passe": MDP})
        self.assertFalse(SecondFacteur.objects.exists())
        self.assertEqual(len(mail.outbox), 3)
        self.assertIn("désactivée", mail.outbox[2].body)
        cible = self.compte("bob@exemple.org")
        self.facteur(cible)
        chef = self.entrer(self.compte("chef@exemple.org", "attribuer_droits"))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("double_auth_retirer", args=[cible.pk]))
        self.assertEqual(mail.outbox[-1].to, [cible.email])
        self.assertIn("administrateur a retiré", mail.outbox[-1].body)

    def test_retirer_un_moyen_a_la_fois(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        self.facteur(compte, "les deux")
        self.client.post(reverse("double_auth_retirer_email"), {"mot_de_passe": "faux"})
        self.assertTrue(SecondFacteur.objects.get().email)
        self.client.post(reverse("double_auth_retirer_email"), {"mot_de_passe": MDP})
        sf = SecondFacteur.objects.get()
        self.assertFalse(sf.email)
        self.assertTrue(sf.application)

    def test_dernier_moyen_refuse_si_obligatoire(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        self.facteur(compte, "email")
        Instance.objects.update(double_auth="tous")
        self.client.post(reverse("double_auth_retirer_email"), {"mot_de_passe": MDP})
        self.assertTrue(SecondFacteur.objects.get().email)

    def test_oublier_ferme_les_autres_sessions_et_les_appareils(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        sf = self.facteur(compte)
        reponse = HttpResponse()
        da.memoriser(reponse, compte, sf)
        autre = Client()
        autre.force_login(compte)
        self.client.post(reverse("double_auth_oublier"))
        self.assertEqual(autre.get(reverse("accueil")).status_code, 302)
        self.assertEqual(self.client.get(reverse("accueil")).status_code, 200)
        connu = Client()
        connu.cookies[f"appareil_{compte.pk}"] = reponse.cookies[f"appareil_{compte.pk}"].value
        self.assertRedirects(self.connecter(compte, connu), reverse("verification"))

    def test_oublier_coupe_les_assistants_du_compte(self):
        compte, autre = self.compte("ana@exemple.org"), self.compte("bob@exemple.org")
        for c in (compte, autre):
            c.is_superuser = True
            c.save()
        application = Application.objects.create(name="Essai", redirect_uris="https://exemple.org/", client_type="public", authorization_grant_type="authorization-code")
        demain = timezone.now() + timedelta(days=1)
        for c in (compte, autre):
            commun = {"user": c, "application": application}
            acces = AccessToken.objects.create(token=f"a{c.pk}", expires=demain, scope="read", **commun)
            RefreshToken.objects.create(token=f"r{c.pk}", access_token=acces, **commun)
            Grant.objects.create(code=f"g{c.pk}", expires=demain, redirect_uri="https://exemple.org/", scope="read", **commun)
        Instance.objects.update(mcp=True)
        self.entrer(compte)
        self.facteur(compte)
        self.assertContains(self.client.get(reverse("double_auth")), "perdent leur accès")
        self.client.post(reverse("double_auth_oublier"))
        for modele in (Grant, RefreshToken, AccessToken):
            self.assertEqual([x.user for x in modele.objects.all()], [autre])

    def test_session_sans_jeton_garde_l_ancienne_empreinte(self):
        compte = self.compte("ana@exemple.org")
        ancienne = AbstractBaseUser._get_session_auth_hash(compte)
        self.assertEqual(compte.get_session_auth_hash(), ancienne)
        compte.jeton_session = "x"
        self.assertNotEqual(compte.get_session_auth_hash(), ancienne)

    def test_connexion_en_attente_tombe_si_les_sessions_sont_fermees(self):
        compte = self.compte("ana@exemple.org")
        sf = self.facteur(compte)
        self.connecter(compte)
        Utilisateur.objects.filter(pk=compte.pk).update(jeton_session="nouveau")
        self.verifier(da.code_courant(dechiffrer(sf.secret)))
        self.assertFalse(self.connecte())

    def test_appareil_memorise_oublie_a_l_ajout_d_un_moyen(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        sf = self.facteur(compte)
        reponse = HttpResponse()
        da.memoriser(reponse, compte, sf)
        self.ajouter("application")
        connu = Client()
        connu.cookies[f"appareil_{compte.pk}"] = reponse.cookies[f"appareil_{compte.pk}"].value
        self.assertRedirects(self.connecter(compte, connu), reverse("verification"))

    @avec_mail()
    def test_changer_l_email_quand_l_application_est_aussi_active(self):
        soi = self.compte("zoe@exemple.org", "modifier_utilisateur")
        self.facteur(soi, "les deux")
        self.client.force_login(soi)
        champs = {"prenom": "Zoe", "nom": "Test", "couleur": "#0f4c5c", "email": "z2@exemple.org"}
        self.assertContains(self.client.post(reverse("utilisateur_modifier", args=[soi.pk]), champs), "retirez d&#x27;abord le moyen e-mail")
        self.assertEqual(Utilisateur.objects.get(pk=soi.pk).email, "zoe@exemple.org")

    # Administrateur : l'application est exigée

    def admin(self, email="chef@exemple.org"):
        compte = self.compte(email)
        Utilisateur.objects.filter(pk=compte.pk).update(is_superuser=True)
        return Utilisateur.objects.get(pk=compte.pk)

    def apres_le_delai(self, compte):
        Utilisateur.objects.filter(pk=compte.pk).update(double_auth_depuis=timezone.now() - timedelta(days=15))

    @avec_mail()
    def test_administrateur_avec_l_email_seul(self):
        admin = self.admin()
        self.facteur(admin, "email")
        Instance.objects.update(double_auth="administrateurs")
        self.entrer(admin)
        self.assertContains(self.client.get(reverse("accueil")), "sera obligatoire à partir du")  # en rappel : l'e-mail ne suffit pas
        self.apres_le_delai(admin)
        self.assertRedirects(self.client.get(reverse("profil")), reverse("double_auth_activer"))
        # Il se connecte encore par e-mail, sans être enfermé dehors.
        self.client.logout()
        self.connecter(admin)
        self.verifier(re.search(r"\?code=(\d{6})", mail.outbox[0].body)[1])
        self.assertTrue(self.connecte())
        self.assertRedirects(self.client.get(reverse("profil")), reverse("double_auth_activer"))
        # Page d'activation : l'application est présélectionnée, avec la raison.
        reponse = self.client.get(reverse("double_auth_activer"))
        self.assertContains(reponse, "vous devez utiliser une application")
        self.assertContains(reponse, 'id="id_moyen_1" checked')
        # Le parcours aboutit, avec les seules pages permises.
        self.ajouter("application")
        sf = SecondFacteur.objects.get()
        self.assertTrue(sf.email and sf.application)
        self.assertEqual(self.client.get(reverse("profil")).status_code, 200)
        self.assertIsNone(Utilisateur.objects.get(pk=admin.pk).double_auth_depuis)

    def test_administrateur_ne_retire_pas_l_application_mais_la_remplace(self):
        admin = self.entrer(self.admin())
        self.facteur(admin, "les deux")
        Instance.objects.update(double_auth="administrateurs")
        reponse = self.client.post(reverse("double_auth_retirer_application"), {"mot_de_passe": MDP}, follow=True)
        self.assertContains(reponse, "Ce moyen est obligatoire")
        self.assertTrue(SecondFacteur.objects.get().application)
        self.client.post(reverse("double_auth_retirer_email"), {"mot_de_passe": MDP})  # l'e-mail, oui
        self.assertFalse(SecondFacteur.objects.get().email)
        self.assertRedirects(self.ajouter("application"), reverse("double_auth"))
        # Sans obligation, il garde le choix.
        Instance.objects.update(double_auth="personne")
        self.client.post(reverse("double_auth_retirer_application"), {"mot_de_passe": MDP})
        self.assertFalse(SecondFacteur.objects.exists())

    def test_compte_ordinaire_avec_l_email_seul_est_en_regle(self):
        compte = self.compte("ana@exemple.org")
        self.facteur(compte, "email")
        Instance.objects.update(double_auth="tous")
        self.entrer(compte)
        self.assertNotContains(self.client.get(reverse("accueil")), "sera obligatoire")
        self.assertIsNone(Utilisateur.objects.get().double_auth_depuis)
        self.assertTrue(da.en_regle(compte, "tous", True, False))
        self.assertFalse(da.en_regle(self.admin("a@exemple.org"), "tous", True, False))


class AdministrateurTests(Base):
    def admin(self, email="admin@exemple.org"):
        compte = self.compte(email)
        Utilisateur.objects.filter(pk=compte.pk).update(is_superuser=True)
        compte.refresh_from_db()
        return compte

    def test_tout_le_catalogue_sans_droits_propres(self):
        admin = self.admin()
        self.assertEqual(len(droits(admin)), catalogue().count())
        self.assertIn(admin, titulaires("socle.attribuer_droits"))
        Utilisateur.objects.filter(pk=admin.pk).update(is_active=False)
        self.assertNotIn(admin, titulaires("socle.attribuer_droits"))
        simple = self.compte("simple@exemple.org", "attribuer_droits")
        self.assertEqual(list(titulaires("socle.attribuer_droits")), [simple])

    def test_les_droits_un_par_un_ne_donnent_pas_la_main_sur_un_administrateur(self):
        admin = self.admin()
        tous = [p.codename for p in catalogue()]
        faux = self.entrer(self.compte("faux@exemple.org", *tous))
        self.assertFalse(peut_gerer(faux, admin))
        for nom in ("utilisateur_modifier", "utilisateur_lien", "utilisateur_activer", "utilisateur_droits", "double_auth_retirer"):
            for methode in (self.client.get, self.client.post):
                with self.subTest(nom=nom, methode=methode.__name__):
                    self.assertIn(methode(reverse(nom, args=[admin.pk])).status_code, (403, 405))
        self.client.post(reverse("utilisateur_droits", args=[admin.pk]), {})
        self.assertTrue(Utilisateur.objects.get(pk=admin.pk).is_superuser)
        self.assertTrue(peut_gerer(self.admin("autre@exemple.org"), admin))

    def test_seul_un_administrateur_en_nomme_un(self):
        cible = self.compte("cible@exemple.org")
        url = reverse("utilisateur_droits", args=[cible.pk])
        faux = self.entrer(self.compte("faux@exemple.org", "attribuer_droits"))
        self.client.post(url, {"administrateur": "on"})
        self.assertFalse(Utilisateur.objects.get(pk=cible.pk).is_superuser)
        self.entrer(self.admin())
        self.client.post(url, {"administrateur": "on"})
        self.assertTrue(Utilisateur.objects.get(pk=cible.pk).is_superuser)
        self.assertTrue(Journal.objects.filter(action="Droits modifiés", niveau=Journal.Niveau.WARNING, detail__contains="Administrateur").exists())
        # Les droits un par un restent attribuables aux autres comptes.
        autre = self.compte("autre@exemple.org")
        self.client.post(reverse("utilisateur_droits", args=[autre.pk]), {f"droit_{permission('gerer_lieux').pk}": "on"})
        self.assertEqual(droits(autre), {"socle.gerer_lieux"})

    def test_dernier_administrateur(self):
        seul = self.entrer(self.admin())
        url = reverse("utilisateur_droits", args=[seul.pk])
        self.assertContains(self.client.post(url, {"x": "1"}), "Il faut au moins un administrateur actif")
        self.assertTrue(Utilisateur.objects.get(pk=seul.pk).is_superuser)
        self.assertTrue(dernier_administrateur(seul))
        autre = self.admin("autre@exemple.org")
        self.assertFalse(dernier_administrateur(seul))
        self.client.post(url, {"x": "1"})
        self.assertFalse(Utilisateur.objects.get(pk=seul.pk).is_superuser)
        self.assertTrue(dernier_administrateur(autre))

    def test_dernier_administrateur_pas_desactive(self):
        cible = self.admin()
        acteur = self.entrer(self.compte("chef@exemple.org", "desactiver_utilisateur"))
        Utilisateur.objects.filter(pk=acteur.pk).update(is_superuser=True)
        self.admin("autre@exemple.org")
        with mock.patch("socle.views.dernier_administrateur", return_value=True):
            reponse = self.client.post(reverse("utilisateur_activer", args=[cible.pk]), {"actif": "0"}, follow=True)
        self.assertContains(reponse, "Il faut au moins un administrateur actif")
        self.assertTrue(Utilisateur.objects.get(pk=cible.pk).is_active)
        self.client.post(reverse("utilisateur_activer", args=[cible.pk]), {"actif": "0"})
        self.assertFalse(Utilisateur.objects.get(pk=cible.pk).is_active)

    def test_affichage(self):
        self.entrer(self.compte("chef@exemple.org", "voir_utilisateurs", "attribuer_droits"))
        self.admin()
        self.assertContains(self.client.get(reverse("utilisateurs")), '<b class="e oui">Administrateur</b>')
        self.entrer(self.admin("autre@exemple.org"))
        self.assertContains(self.client.get(reverse("profil")), "Administrateur")


class DurcissementTests(Base):
    def periment(self, form_class, **donnees):
        """Formulaire chargé avec une instance périmée, puis la base change (droits, état, mot de passe, sessions) avant l'enregistrement."""
        compte = self.compte("ana@exemple.org")
        perime = Utilisateur.objects.get(pk=compte.pk)
        form = form_class(donnees, instance=perime)
        self.assertTrue(form.is_valid(), form.errors)
        frais = Utilisateur.objects.get(pk=compte.pk)
        frais.set_password("autre-mot-de-passe-1")
        frais.is_superuser, frais.is_active, frais.jeton_session = True, False, "j"
        frais.save()
        form.save()
        compte.refresh_from_db()
        self.assertEqual((compte.is_superuser, compte.is_active, compte.jeton_session), (True, False, "j"))
        self.assertTrue(compte.check_password("autre-mot-de-passe-1"))
        return compte

    def test_profil_ne_reecrit_que_ses_champs(self):
        compte = self.periment(ProfilForm, prenom="Anne", nom="Test", debut_semaine=0, notifications=[], urgentes="on")
        self.assertEqual(compte.prenom, "Anne")
        self.assertNotEqual(compte.sans_notifications, [])

    def test_modification_de_compte_ne_reecrit_que_ses_champs(self):
        compte = self.periment(UtilisateurForm, prenom="Anne", nom="Test", email="ana@exemple.org", couleur="#0f4c5c")
        self.assertEqual(compte.prenom, "Anne")

    def test_choix_de_mot_de_passe_ne_reecrit_que_le_mot_de_passe(self):
        compte = self.compte("ana@exemple.org")
        perime = Utilisateur.objects.get(pk=compte.pk)
        form = ChoixForm(perime, {"new_password1": "encore-un-autre-1", "new_password2": "encore-un-autre-1"})
        self.assertTrue(form.is_valid())
        Utilisateur.objects.filter(pk=compte.pk).update(is_superuser=True, jeton_session="j")
        form.save()
        compte.refresh_from_db()
        self.assertEqual((compte.is_superuser, compte.jeton_session), (True, "j"))
        self.assertTrue(compte.check_password("encore-un-autre-1"))

    def test_le_corps_est_lu_avant_le_compte(self):
        compte, vu = self.compte("ana@exemple.org"), []
        request = RequestFactory().post("/x/", {"a": "1"})
        request.user = SimpleLazyObject(lambda: vu.append(hasattr(request, "_post")) or compte)
        da.ObligationMiddleware(lambda r: HttpResponse())(request)
        self.assertEqual(vu, [True])

    def test_lien_d_acces_perime_par_la_nomination(self):
        compte = self.compte("ana@exemple.org")
        chemin = chemin_acces(compte)
        Utilisateur.objects.filter(pk=compte.pk).update(is_superuser=True)
        self.assertFalse(LienTests.choisir(self, chemin))

    @avec_mail()
    def test_lien_d_oubli_perime_par_la_nomination(self):
        compte = self.compte("ana@exemple.org")
        self.client.post(reverse("password_reset"), {"email": compte.email})
        chemin = re.search(r"http://[^/]+(/password/set/\S+)", mail.outbox[0].body)[1]
        Utilisateur.objects.filter(pk=compte.pk).update(is_superuser=True)
        self.assertFalse(LienTests.choisir(self, chemin))

    def test_page_des_droits_montre_l_adresse(self):
        cible = self.compte("ana@exemple.org")
        self.entrer(self.compte("chef@exemple.org", "attribuer_droits"))
        self.assertContains(self.client.get(reverse("utilisateur_droits", args=[cible.pk])), "ana@exemple.org")

    @avec_mail()
    def test_ajouter_l_email_ne_redonne_pas_14_jours_a_un_administrateur(self):
        admin = self.entrer(self.compte("chef@exemple.org"))
        Utilisateur.objects.filter(pk=admin.pk).update(is_superuser=True)
        Instance.objects.update(double_auth="administrateurs")
        self.client.get(reverse("accueil"))
        debut = timezone.now() - timedelta(days=13)
        Utilisateur.objects.filter(pk=admin.pk).update(double_auth_depuis=debut)
        kit = DoubleAuthTests.ajouter(self, "email")
        self.assertContains(kit, "sera obligatoire")  # pas en règle : le rappel reste
        self.client.get(reverse("accueil"))
        self.assertEqual(Utilisateur.objects.get(pk=admin.pk).double_auth_depuis, debut)

    def test_reglage_d_obligation_reserve_aux_administrateurs(self):
        champs = {"tri_personnes": "prenom", "debut_semaine": 6, "ecrire_champ": "to", "langue_unique": "FR", "zone_aelf": "france", "langue": "fr", "journal_niveau": 20, "journal_debug": 1, "journal_info": 2, "journal_warning": 3, "journal_critical": 0, "confirmations": []}
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        page = self.client.get(reverse("reglages_securite"))
        self.assertContains(page, "Seul un administrateur peut changer ce réglage")
        self.client.post(reverse("reglages_securite"), champs | {"double_auth": "tous"})
        self.assertEqual(Instance.objects.get().double_auth, "personne")
        admin = self.compte("chef@exemple.org")
        Utilisateur.objects.filter(pk=admin.pk).update(is_superuser=True)
        self.entrer(admin)
        self.client.post(reverse("reglages_securite"), champs | {"double_auth": "tous", "fuseau": "Europe/Paris"})
        self.assertEqual(Instance.objects.get().double_auth, "tous")


class LotF2Tests(Base):
    """E-mails : conseil de sécurité, nom / service, copie de débogage, actions réglables ; lien de double authentification ; bandeau et récapitulatif."""

    def reglages(self, **champs):
        base = {"fond": "#f3f5f5", "logo": "gauche", "logo_taille": "48", "largeur": "600", "bouton": "plein", "arrondi": "on", "accent": ""}
        base |= {f"etat_{c}": v for c, v in ETATS.items()} | {f"envoi_{c}": "on" for c in MODELES} | {f"{c}_{cle}": "" for cle in MODELES for c in ("sujet", "texte")}
        return self.client.post(reverse("reglages_emails"), base | champs)

    def test_oubli_donne_un_conseil_de_securite(self):
        cible = self.compte("ana@exemple.org")
        self.client.post(reverse("password_reset"), {"email": cible.email})
        self.assertNotIn("ignorez", mail.outbox[0].body)
        self.assertIn("changez votre mot de passe", mail.outbox[0].body)

    def test_service_au_dessus_de_l_organisation(self):
        instance = Instance.objects.get()
        self.assertEqual(instance.service, "")  # jamais de valeur par défaut
        self.assertEqual(instance.intitule, instance.nom)
        Instance.objects.update(service="Musique liturgique", nom="Paroisse X")
        instance.refresh_from_db()
        self.assertEqual(instance.intitule, "Musique liturgique // Paroisse X")
        self.assertIn("Musique liturgique // Paroisse X", composer("orgue_recue", instance, {"orgue": "O"})[1])
        self.assertContains(self.client.get(reverse("connexion")), "Musique liturgique // Paroisse X")

    @avec_mail()
    def test_copie_de_debogage(self):
        envoyer("orgue_recue", "a@exemple.org", {"orgue": "O"})
        self.assertEqual(mail.outbox[0].bcc, [])
        Instance.objects.update(copie_debug="debug@exemple.org")
        envoyer("orgue_recue", "a@exemple.org", {"orgue": "O"})
        envoyer_compte("oubli", "b@exemple.org", "Sujet", "Bonjour")  # e-mail de compte : jamais copié
        self.assertEqual([m.bcc for m in mail.outbox[1:]], [["debug@exemple.org"], []])
        self.assertNotIn("debug@exemple.org", mail.outbox[1].message().as_string().split("\n\n")[0].replace("Bcc", ""))  # copie cachée : pas dans les en-têtes
        self.assertEqual(Journal.objects.filter(action="E-mail copié à l'adresse de débogage").count(), 1)

    def test_copie_de_debogage_reservee_a_son_droit(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        champs = {"tri_personnes": "nom", "debut_semaine": 0, "ecrire_champ": "to", "langue_unique": "FR", "zone_aelf": "france", "langue": "fr", "double_auth": "personne", "journal_niveau": 20, "journal_debug": 1, "journal_info": 2, "journal_warning": 3, "journal_critical": 0, "copie_debug": "debug@exemple.org"}
        self.client.post(reverse("reglages_journal"), champs)
        self.assertEqual(Instance.objects.get().copie_debug, "")
        self.entrer(self.compte("bob@exemple.org", "modifier_instance", "regler_copie_debug"))
        self.client.post(reverse("reglages_journal"), champs)
        self.assertEqual(Instance.objects.get().copie_debug, "debug@exemple.org")
        self.assertTrue(Journal.objects.filter(action="Copie de débogage modifiée", detail="debug@exemple.org").exists())
        page = self.client.get(reverse("reglages_journal"))
        self.assertContains(page, "copie cachée")  # bandeau visible
        self.assertContains(page, "Copie de débogage des e-mails d")
        self.assertContains(self.client.get(reverse("reglages_personnes")), "Copie des messages « Écrire à »")

    @avec_mail()
    def test_actions_d_email(self):
        self.assertTrue(envoyer("orgue_recue", "a@exemple.org", {"orgue": "O"}))  # rien ne change tant qu'on ne règle pas
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        champs = {"envoi_orgue_recue": "", "confirmation_orgue_refusee": "on"}
        self.reglages(**champs)
        self.assertEqual(Instance.objects.get().actions_email, {"orgue_recue": {"envoyer": False}, "orgue_refusee": {"confirmer": True}})
        avant = len(mail.outbox)
        self.assertFalse(envoyer("orgue_recue", "a@exemple.org", {"orgue": "O"}))
        self.assertTrue(envoyer("orgue_refusee", "a@exemple.org", {"orgue": "O"}))
        envoyer_compte("oubli", "b@exemple.org", "Sujet", "Bonjour")  # les e-mails de compte ne se désactivent pas
        self.assertEqual(len(mail.outbox), avant + 2)
        self.assertNotIn("envoi_oubli", self.client.get(reverse("reglages_emails")).context["form"].fields)
        self.reglages()  # coche « Envoyer » partout, sans confirmation : retour à l'origine
        self.assertEqual(Instance.objects.get().actions_email, {})

    def test_confirmation_avant_l_envoi_sur_la_page_des_demandes(self):
        orgue = Orgue.objects.create(nom="Grand orgue", lieu=Lieu.objects.create(nom="Chapelle"))
        debut = (timezone.now() + timedelta(days=3)).replace(second=0, microsecond=0)
        demande = Reservation.objects.create(orgue=orgue, debut=debut, fin=debut + timedelta(hours=1), email="a@exemple.org", groupe="Chorale", acceptee=False)
        self.entrer(self.compte("ana@exemple.org", "voir_orgues", "gerer_orgues"))
        champs = {"accepte": "1", "de": f"{timezone.localtime(debut):%H:%M}", "a": f"{timezone.localtime(debut + timedelta(hours=1)):%H:%M}"}
        url = reverse("reservation_traiter", args=[demande.pk])
        Instance.objects.update(actions_email={"orgue_acceptee": {"confirmer": True}})
        page = self.client.post(url, champs)  # rien n'est décidé : trois issues
        for texte in ("Décider et envoyer l'e-mail", "Décider sans envoyer", "Annuler"):
            self.assertContains(page, texte)
        demande.refresh_from_db()
        self.assertFalse(demande.acceptee)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, champs | {"envoi": "0"})
        demande.refresh_from_db()
        self.assertTrue(demande.acceptee)
        self.assertEqual(mail.outbox, [])  # décidé, sans e-mail
        Instance.objects.update(actions_email={"orgue_acceptee": {"confirmer": True, "envoyer": False}})  # pas d'envoi, pas de question
        autre = Reservation.objects.create(orgue=orgue, debut=debut + timedelta(days=1), fin=debut + timedelta(days=1, hours=1), email="b@exemple.org", groupe="Autre", acceptee=False)
        self.client.post(reverse("reservation_traiter", args=[autre.pk]), champs)  # mêmes heures : le jour suivant, sans conflit
        autre.refresh_from_db()
        self.assertTrue(autre.acceptee)

    @avec_mail()
    def test_lien_d_ajout_de_la_double_authentification_par_email(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": "email"})
        lien = re.search(r"http\S*(/two-factor/confirm/\?code=(\d{6}))", mail.outbox[0].body)
        self.assertTrue(lien)
        page = self.client.get(lien[1])  # le lien ne valide rien : écran simple, case et un bouton
        self.assertContains(page, "Entrer dans l")
        self.assertContains(page, "30 jours")
        self.assertFalse(SecondFacteur.objects.exists())
        reponse = self.client.post(reverse("double_auth_confirmer"), {"code": "000000" if lien[2] != "000000" else "111111", "lien": "1"})
        self.assertContains(reponse, "Code incorrect")
        self.assertFalse(SecondFacteur.objects.exists())
        reponse = self.client.post(reverse("double_auth_confirmer"), {"code": lien[2], "lien": "1", "souvenir": "on"})
        self.assertEqual(reponse.status_code, 200)  # premier moyen : les codes de secours s'affichent une fois
        self.assertIn(da.nom_cookie(compte), reponse.cookies)
        self.assertTrue(SecondFacteur.objects.get().email)
        # Usage unique : le même code ne sert plus.
        self.assertRedirects(self.client.get(reverse("double_auth_confirmer")), reverse("double_auth"))

    @avec_mail()
    def test_lien_d_ajout_entre_dans_l_application(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        SecondFacteur.objects.create(utilisateur=compte, email=False, secret=chiffrer(da.secret_neuf()), jeton="j", secours=[])
        self.client.post(reverse("double_auth_activer"), {"mot_de_passe": MDP, "moyen": "email"})
        code = re.search(r"\?code=(\d{6})", mail.outbox[0].body)[1]
        reponse = self.client.post(reverse("double_auth_confirmer"), {"code": code, "lien": "1"})
        self.assertRedirects(reponse, reverse("accueil"), fetch_redirect_response=False)
        self.assertNotIn(da.nom_cookie(compte), reponse.cookies)  # case non cochée : aucun appareil mémorisé

    def test_sondage_des_notifications(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        url = reverse("notifications_nouvelles")
        self.assertEqual(self.client.get(url, {"after": 0}).json(), {"n": 0, "pk": 0, "texte": ""})
        ancienne = Notification.objects.create(destinataire=compte, texte="Vieille")
        autre = Notification.objects.create(destinataire=self.compte("bob@exemple.org"), texte="Pas la sienne")
        nouvelle = Notification.objects.create(destinataire=compte, texte="Première ligne\nsuite")
        self.assertEqual(self.client.get(url, {"after": ancienne.pk}).json(), {"n": 1, "pk": nouvelle.pk, "texte": "Première ligne"})
        self.assertEqual(self.client.get(url, {"after": "x' OR 1"}).json()["n"], 2)
        self.assertNotIn(str(autre.texte), self.client.get(url, {"after": 0}).content.decode())
        self.assertFalse(Notification.objects.get(pk=nouvelle.pk).lue)  # le sondage ne marque rien comme lu
        page = self.client.get(reverse("accueil"))
        self.assertContains(page, 'aria-live="polite"')
        self.assertContains(page, f'data-derniere="{nouvelle.pk}"')
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def changements(self, compte, n, **extra):
        liste = [Notification(destinataire=compte, texte=f"Votre poste a changé : {i}", importante=True, echeance=timezone.now() + timedelta(days=2), genre="presence", **extra) for i in range(n)]
        Notification.objects.bulk_create(liste)

    def test_recapitulatif_hebdomadaire(self):
        ana, bob = self.compte("ana@exemple.org"), self.compte("bob@exemple.org")
        self.changements(ana, 3)
        Notification.objects.create(destinataire=ana, texte="Loin", importante=True, echeance=timezone.now() + timedelta(days=30), genre="presence")
        Instance.objects.update(recap_jour=timezone.localdate().weekday())
        recapituler()
        recap = Notification.objects.get(genre="recap")
        self.assertEqual(recap.destinataire, ana)  # bob n'a rien : rien reçu
        self.assertIn("3 changements", recap.texte)
        self.assertNotIn("Loin", recap.texte)
        recapituler()  # une seule fois par jour choisi
        self.assertEqual(Notification.objects.filter(genre="recap").count(), 1)
        self.entrer(ana)
        self.assertContains(self.client.get(reverse("accueil")), "Changements de la semaine")
        self.assertContains(self.client.get(reverse("notifications")), "3 changements")
        self.assertNotContains(self.entrer(bob) and self.client.get(reverse("accueil")), "Changements de la semaine")

    def test_recapitulatif_tres_nombreux_changements(self):
        ana = self.compte("ana@exemple.org")
        self.changements(ana, 600)
        Instance.objects.update(recap_jour=timezone.localdate().weekday())
        recapituler()
        recap = Notification.objects.get(genre="recap")
        lignes = recap.texte.split("\n")
        self.assertEqual(len(lignes), 1 + MAX_LIGNES + 1)  # titre, lignes bornées, « et x autres »
        self.assertIn("600 changements", lignes[0])
        self.assertEqual(lignes[-1], f"et {600 - MAX_LIGNES} autres")

    def test_recapitulatif_se_desactive_dans_le_profil(self):
        ana = self.compte("ana@exemple.org")
        self.changements(ana, 2)
        ana.sans_notifications = ["recap"]  # avant toute page : le premier passage du jour envoie le récapitulatif
        ana.save()
        self.entrer(ana)
        self.assertContains(self.client.get(reverse("profil")), Notification.Genre.RECAP.label)
        Instance.objects.update(recap_jour=timezone.localdate().weekday())
        recapituler()
        self.assertFalse(Notification.objects.filter(genre="recap").exists())

    def test_recapitulatif_attend_son_jour(self):
        ana = self.compte("ana@exemple.org")
        self.changements(ana, 2)
        Instance.objects.update(recap_jour=(timezone.localdate().weekday() + 1) % 7, recap_le=timezone.localdate())
        recapituler()
        self.assertFalse(Notification.objects.filter(genre="recap").exists())


class AnnuaireTests(Base):
    def setUp(self):
        super().setUp()
        Exterieur.objects.create(nom="Marie Dupont", email="marie@ex.fr", telephone="0102030405")
        Facteur.objects.create(nom="Atelier Orgue", contact="01 99 99 99 99")
        self.marie = self.compte("marie@ex.fr", "voir_utilisateurs")
        orgue = Orgue.objects.create(nom="Grand orgue", lieu=Lieu.objects.create(nom="Église"))
        Reservation.objects.create(
            orgue=orgue, debut=timezone.now(), fin=timezone.now() + timedelta(hours=1), groupe="Chorale X", email="chorale@x.fr", contact="0600000000"
        )

    def page(self, compte, **params):
        self.entrer(compte)
        return self.client.get(reverse("annuaire"), params)

    def test_droit_obligatoire(self):
        self.assertEqual(self.page(self.compte("a@a.fr", "voir_utilisateurs")).status_code, 403)

    def test_chaque_type_demande_son_droit(self):
        r = self.page(self.compte("b@a.fr", "voir_annuaire"))
        self.assertNotContains(r, "Marie Dupont")
        self.assertNotContains(r, "Atelier Orgue")
        self.assertNotContains(r, "chorale@x.fr")

    def test_coordonnees_de_reservation_reservees_a_la_gestion(self):
        r = self.page(self.compte("c@a.fr", "voir_annuaire", "voir_reservants"))
        self.assertContains(r, "Chorale X")
        self.assertNotContains(r, "chorale@x.fr")
        self.assertNotContains(r, "0600000000")
        r = self.page(self.compte("d@a.fr", "voir_annuaire", "voir_reservants", "gerer_orgues"))
        self.assertContains(r, "chorale@x.fr")

    def test_doublon_regroupe_et_filtre(self):
        r = self.page(self.compte("e@a.fr", "voir_annuaire", "voir_utilisateurs", "gerer_exterieurs"), q="marie")
        self.assertEqual(len(r.context["fiches"]), 1)
        self.assertEqual(len(r.context["fiches"][0]["types"]), 2)
        r = self.page(self.compte("f@a.fr", "voir_annuaire", "voir_utilisateurs", "gerer_exterieurs"), types="guest")
        self.assertEqual([f["nom"] for f in r.context["fiches"]], ["Marie Dupont"])


    def test_la_ligne_d_un_utilisateur_mene_a_sa_fiche(self):
        r = self.page(self.compte("g@a.fr", "voir_annuaire", "voir_utilisateurs", "modifier_utilisateur"))
        self.assertContains(r, reverse("utilisateur_voir", args=[self.marie.pk]))
        self.assertNotContains(r, reverse("utilisateur_modifier", args=[self.marie.pk]))

    def test_la_ligne_ouvre_la_premiere_fiche(self):
        # Sans nom de famille commun : regroupés par e-mail, l'extérieur vient avant le compte dans l'ordre des noms.
        Exterieur.objects.update(nom="Aaa")
        r = self.page(self.compte("h@a.fr", "voir_annuaire", "voir_utilisateurs", "gerer_exterieurs"), types="guest")
        (ligne,) = r.context["fiches"]
        self.assertEqual(ligne["url"], reverse("utilisateur_voir", args=[self.marie.pk]))
        self.assertContains(r, 'class="etendu" href="%s"' % ligne["url"])
        self.assertContains(r, 'class="e" href="%s"' % reverse("exterieur_modifier", args=[Exterieur.objects.get().pk]))

    def test_demandeur_mene_a_sa_derniere_reservation_ouvrable(self):
        premiere = Reservation.objects.get()
        champs = {"orgue": premiere.orgue, "debut": premiere.debut, "fin": premiere.fin, "groupe": "Chorale X", "email": "chorale@x.fr"}
        derniere = Reservation.objects.create(**champs)
        Reservation.objects.create(**champs, refusee=True)  # sans page
        Reservation.objects.create(**champs | {"groupe": EFFACE, "email": ""})
        r = self.page(self.compte("i@a.fr", "voir_annuaire", "voir_reservants", "gerer_orgues", "voir_orgues"), types="requester")
        (ligne,) = r.context["fiches"]
        self.assertEqual(ligne["url"], reverse("reservation", args=[derniere.pk]))
        self.assertEqual(self.client.get(ligne["url"]).status_code, 200)
        for n, droits in enumerate([("voir_orgues",), ("gerer_orgues",)]):  # la page lui serait refusée
            r = self.page(self.compte(f"j{n}@a.fr", "voir_annuaire", "voir_reservants", *droits), types="requester")
            self.assertEqual([f["url"] for f in r.context["fiches"]], [""])
            self.assertNotContains(r, 'class="etendu"')

    def test_fiches_anonymisees_absentes(self):
        anonymiser(Exterieur.objects.get())
        r = self.page(self.compte("k@a.fr", "voir_annuaire", "gerer_exterieurs"))
        self.assertEqual(r.context["fiches"], [])


class RetourFicheTests(Base):
    def test_retour_a_la_fiche_apres_modification(self):
        cible = self.compte("cible@a.fr")
        droits = ("modifier_utilisateur", "attribuer_droits", "gerer_competences")
        self.entrer(self.compte("a@a.fr", "voir_utilisateurs", *droits))
        fiche = reverse("utilisateur_voir", args=[cible.pk])
        champs = {"email": cible.email, "prenom": "Cible", "nom": "Test", "couleur": cible.couleur}
        self.assertRedirects(self.client.post(reverse("utilisateur_modifier", args=[cible.pk]), champs), fiche)
        self.assertRedirects(self.client.post(reverse("utilisateur_droits", args=[cible.pk]), {"envoi": "1"}), fiche)
        self.assertRedirects(self.client.post(reverse("competences", args=[cible.pk]), {"envoi": "1"}), fiche)
        # Sans le droit de voir les utilisateurs : l'accueil.
        self.entrer(self.compte("b@a.fr", *droits))
        self.assertRedirects(self.client.post(reverse("competences", args=[cible.pk]), {"envoi": "1"}), reverse("accueil"), fetch_redirect_response=False)


class EmailUniqueTests(Base):
    def test_exterieur_et_compte_ne_partagent_pas_un_email(self):
        self.compte("a@a.fr")
        Exterieur.objects.create(nom="Un", email="B@a.fr")
        Exterieur.objects.create(nom="Sans1")
        Exterieur.objects.create(nom="Sans2")  # plusieurs e-mails vides : permis
        for email in ("A@A.fr", "b@a.fr"):
            with self.assertRaises(ValidationError):
                Exterieur(nom="Deux", email=email).full_clean()
        Exterieur.objects.get(nom="Un").full_clean()  # lui-même : permis

    def test_compte_refuse_l_email_d_un_exterieur_seulement_si_modifie(self):
        from .forms import UtilisateurForm

        Exterieur.objects.create(nom="Un", email="b@a.fr")
        données = {"prenom": "P", "nom": "N", "email": "b@a.fr", "telephone": "", "telephone_pro": "", "couleur": "#0f4c5c"}
        self.assertIn("email", UtilisateurForm({**données, "email": "B@a.fr"}).errors)
        ancien = self.compte("c@a.fr")
        Utilisateur.objects.filter(pk=ancien.pk).update(email="b@a.fr")  # doublon préexistant
        ancien.refresh_from_db()
        self.assertNotIn("email", UtilisateurForm(données, instance=ancien).errors)

    def test_doublons_signales_sans_modification(self):
        from planning.models import doublons_email

        self.compte("c@a.fr")
        Exterieur.objects.bulk_create([Exterieur(nom="Un", email="C@a.fr")])
        self.assertEqual(doublons_email(), [("c@a.fr", [str(Utilisateur.objects.get(email="c@a.fr")), "Un"])])
        self.assertEqual(Exterieur.objects.get().email, "C@a.fr")


class FonctionsEtDroitsTests(Base):
    def setUp(self):
        super().setUp()
        self.modele = Group.objects.create(name="Modèle chef")
        self.modele.permissions.add(permission("voir_utilisateurs"))
        self.autre = Group.objects.create(name="Modèle autre")
        self.autre.permissions.add(permission("voir_utilisateurs"))
        self.chef, self.chantre = Fonction.objects.create(nom="Chef"), Fonction.objects.create(nom="Chantre")
        self.chef.modeles.add(self.modele)
        self.chantre.modeles.add(self.autre)
        self.acteur = self.entrer(self.compte("m@a.fr", "gerer_competences", "voir_utilisateurs"))
        self.paul = self.compte("p@a.fr")
        self.url = reverse("competences", args=[self.paul.pk])

    def test_ajouter_demande_confirmation_puis_octroie(self):
        r = self.client.post(self.url, {"roles": [self.chef.pk]})
        self.assertTemplateUsed(r, "planning/competences_droits.html")
        self.assertFalse(self.paul.competences.exists())
        self.assertFalse(self.paul.user_permissions.exists())
        self.client.post(self.url, {"roles": [self.chef.pk], "droits": "non"})
        self.assertTrue(self.paul.competences.filter(pk=self.chef.pk).exists())
        self.assertFalse(self.paul.user_permissions.exists())
        self.paul.competences.clear()
        self.client.post(self.url, {"roles": [self.chef.pk], "droits": "oui"})
        self.assertEqual(list(self.paul.user_permissions.all()), [permission("voir_utilisateurs")])

    def test_droit_non_detenu_par_l_acteur_jamais_octroye(self):
        self.acteur.user_permissions.remove(permission("voir_utilisateurs"))
        r = self.client.post(self.url, {"roles": [self.chef.pk]})
        self.assertTemplateNotUsed(r, "planning/competences_droits.html")
        self.assertFalse(self.paul.user_permissions.exists())

    def test_retrait_propose_sauf_droit_d_une_autre_fonction(self):
        self.paul.competences.add(self.chef, self.chantre)
        self.paul.user_permissions.add(permission("voir_utilisateurs"))
        r = self.client.post(self.url, {"roles": [self.chantre.pk]})  # retire Chef, Chantre porte le même droit
        self.assertTemplateNotUsed(r, "planning/competences_droits.html")
        self.assertTrue(self.paul.user_permissions.exists())
        r = self.client.post(self.url, {"x": "1"})
        self.assertEqual(list(r.context["retirer"]), [permission("voir_utilisateurs")])
        self.assertTrue(self.paul.user_permissions.exists())  # rien avant confirmation
        self.client.post(self.url, {"x": "1", "droits": "oui"})
        self.assertFalse(self.paul.user_permissions.exists())


class InformationTests(Base):
    def test_pages_publiques_et_pied_de_page(self):
        for nom in ("page_mentions", "page_donnees", "page_cookies"):
            r = self.client.get(reverse(nom))
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, reverse("page_cookies"))  # pied de page

    def test_texte_modifie_et_durees_tirees_des_reglages(self):
        Instance.objects.update(mentions_texte="Éditeur : Association Test", dpo_contact="dpo@exemple.org", durees_donnees={"orgue_refusee": 7})
        self.assertContains(self.client.get(reverse("page_mentions")), "Association Test")
        page = self.client.get(reverse("page_donnees"))
        self.assertContains(page, "dpo@exemple.org")
        self.assertContains(page, "7 mois")

    def test_markdown_rendu_sans_html_ni_lien_script(self):
        texte = "## Titre\n**gras**\nsuite [ok](https://exemple.org)\n\n<script>alert(1)</script> <img src=x onerror=a>\n[x](javascript:alert(1)) [y](JaVaScRiPt&#58;a) <javascript:alert(2)> ![i](https://exemple.org/i.png)"
        Instance.objects.update(mentions_texte=texte, donnees_texte=texte, cookies_texte=texte)
        for nom in ("page_mentions", "page_donnees", "page_cookies"):
            page = self.client.get(reverse(nom)).content.decode()
            self.assertIn("<h2>Titre</h2>", page)
            self.assertIn("<strong>gras</strong><br />", page)
            self.assertIn('<a href="https://exemple.org" target="_blank" rel="noopener noreferrer">ok</a>', page)
            self.assertIn("&lt;script&gt;", page)
            for interdit in ("<script>alert", "<img src=x", 'href="javascript', 'href="JaVaScRiPt', "exemple.org/i.png\" alt"):
                self.assertNotIn(interdit, page)

    def test_accord_du_compte_donne_puis_retire(self):
        ana = self.entrer(self.compte("ana@exemple.org"))
        self.assertEqual(self.client.get(reverse("profil")).status_code, 200)  # réglage éteint : rien demandé
        Instance.objects.update(accord_comptes=True)
        self.assertRedirects(self.client.get(reverse("profil")), reverse("accord") + "?next=/profile/", fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("page_donnees")).status_code, 200)
        self.client.post(reverse("accord") + "?next=/profile/")
        ana.refresh_from_db()
        self.assertIsNotNone(ana.accord_donnees_le)
        self.assertEqual(self.client.get(reverse("profil")).status_code, 200)
        self.client.post(reverse("accord_retirer"))
        ana.refresh_from_db()
        self.assertIsNone(ana.accord_donnees_le)
        self.assertEqual(self.client.get(reverse("profil")).status_code, 302)

    def test_reglages_enregistres_par_un_administrateur(self):
        self.entrer(self.compte("adm@exemple.org", "modifier_instance"))
        r = self.client.get(reverse("reglages_donnees"))
        self.assertContains(r, "dpo_contact")


class NettoyageTests(Base):
    def test_notifications_liens_sessions_journal(self):
        from django.contrib.sessions.models import Session
        from planning.models import Lien
        from socle.models import Instance, Journal, Notification

        ana = self.compte("ana@exemple.org")
        vieux = timezone.now() - timedelta(days=200)

        def notif(lue, date):
            n = Notification.objects.create(destinataire=ana, texte="x", lue=lue)
            Notification.objects.filter(pk=n.pk).update(date=date)
            return n.pk

        recente_lue = notif(True, timezone.now() - timedelta(days=5))
        lue = notif(True, timezone.now() - timedelta(days=45))
        non_lue = notif(False, timezone.now() - timedelta(days=45))
        ancienne = notif(False, vieux)
        Lien.objects.create(nature="personnel", empreinte="a", personne=ana, cree=vieux, expire=timezone.now() - timedelta(days=31))
        valable = Lien.objects.create(nature="complet", empreinte="b", personne=ana, cree=vieux, expire=timezone.now() + timedelta(days=1))
        Lien.objects.create(nature="exterieur", empreinte="c", personne=ana, cree=vieux, expire=None)
        Session.objects.create(session_key="vieille", session_data="", expire_date=timezone.now() - timedelta(days=31))
        Session.objects.create(session_key="valide", session_data="", expire_date=timezone.now() + timedelta(days=1))
        ancien = Journal.objects.create(acteur="x", action="y", cible="z")
        Journal.objects.filter(pk=ancien.pk).update(date=vieux)
        Journal.objects.create(acteur="x", action="y", cible="z")

        call_command("erase_data", stdout=mock.Mock())  # aperçu non validé : rien ne part
        self.assertEqual((Notification.objects.count(), Lien.objects.count(), Session.objects.count()), (4, 3, 2))
        self.assertTrue(Journal.objects.filter(pk=ancien.pk).exists())

        donnees.valider(Instance.objects.get())
        call_command("erase_data", stdout=mock.Mock())
        self.assertEqual(set(Notification.objects.values_list("pk", flat=True)), {recente_lue, non_lue})
        self.assertEqual(set(Lien.objects.values_list("empreinte", flat=True)), {"b", "c"})
        self.assertEqual(list(Session.objects.values_list("session_key", flat=True)), ["valide"])
        self.assertTrue(Journal.objects.filter(pk=ancien.pk).exists())  # le journal ne suit que ses durées par niveau


class ValidationApercuTests(Base):
    def test_regle_nouvelle_n_efface_rien_avant_revalidation(self):
        donnees.charger()
        instance = Instance.objects.get()
        donnees.valider(instance)
        instance.refresh_from_db()
        n = len(donnees.EFFACEMENTS)
        sonde = mock.Mock(return_value=3)
        donnees.EFFACEMENTS.append(("Fictive", "fictive", lambda lim: Journal.objects.none(), sonde, str))
        donnees.regle("fictive", "Fictive", 1)
        try:
            self.assertNotIn("Fictive", donnees.effacer(instance))  # règle absente de l'ensemble : ignorée
            sonde.assert_not_called()
            self.assertTrue(donnees.a_valider(instance))
            instance.apercu_regles = []  # ancienne validation : aucune règle
            self.assertEqual(donnees.effacer(instance), {})
            donnees.valider(instance)
            instance.refresh_from_db()
            donnees.effacer(instance)
            sonde.assert_called_once()
        finally:
            del donnees.EFFACEMENTS[n:]
            del donnees.REGLES["fictive"]


class DureeZeroTests(Base):
    def test_zero_n_efface_jamais_et_rappel_au_nouvel_administrateur(self):
        Notification.objects.create(destinataire=self.compte("a@x.fr"), texte="t", lue=True)
        Notification.objects.update(date=timezone.now() - timedelta(days=900))
        self.entrer(self.compte("adm@x.fr", "modifier_instance"))
        self.assertContains(self.client.get(reverse("reglages_donnees")), "Voir les durées")
        page = self.client.get(reverse("reglages_donnees"))
        champs = {n: 0 for n in page.context["form"].fields if n.startswith("duree_")}
        self.client.post(reverse("reglages_donnees"), champs)
        page = self.client.get(reverse("reglages_donnees"))
        self.assertNotContains(page, "Voir les durées")
        self.assertContains(page, "0 : jamais effacé")
        donnees.valider(Instance.objects.get())
        call_command("erase_data", stdout=mock.Mock())
        self.assertEqual(Notification.objects.count(), 1)

    def test_journal_sans_plafond_global(self):
        Instance.objects.update(journal_info=0)
        ligne = Journal.objects.create(acteur="x", action="y", cible="z")
        Journal.objects.filter(pk=ligne.pk).update(date=timezone.now() - timedelta(days=900))
        donnees.valider(Instance.objects.get())
        call_command("erase_data", stdout=mock.Mock())
        purger(Instance.objects.get())
        self.assertTrue(Journal.objects.filter(pk=ligne.pk).exists())
        self.assertIn(("Journal de l'application, niveau Info", "pas d'effacement automatique"), donnees.durees(Instance.objects.get()))


class ExportTests(Base):
    def test_export_compte_sans_donnees_d_autrui(self):
        from planning.models import Absence

        admin = self.compte("rh@x.fr", "exporter_donnees")
        cible = self.compte("cible@x.fr")
        autre = self.compte("autre@x.fr")
        autre.telephone = "0600000000"
        autre.save()
        debut = timezone.make_aware(datetime(2030, 1, 1))
        Absence.objects.create(personne=cible, debut=debut, fin=debut + timedelta(days=1), motif="vacances")
        Absence.objects.create(personne=autre, debut=debut, fin=debut + timedelta(days=1), motif="autre-motif")
        Notification.objects.create(destinataire=cible, texte="autre Test a fait ceci")
        self.entrer(admin)
        reponse = self.client.post(reverse("export_compte", args=[cible.pk]))
        corps = reponse.content.decode()
        self.assertEqual(reponse["Content-Type"], "application/json; charset=utf-8")
        self.assertIn("cible@x.fr", corps)
        self.assertIn("vacances", corps)
        for interdit in ("autre@x.fr", "0600000000", "autre-motif", "rh@x.fr", "autre Test"):
            self.assertNotIn(interdit, corps)
        self.assertTrue(Journal.objects.filter(action__startswith="Export des données", acteur__startswith="rh").exists())
        self.assertNotIn("cible", Journal.objects.get(action__startswith="Export des données").cible)

    def test_export_exige_le_droit_et_chacun_exporte_le_sien(self):
        cible = self.compte("cible@x.fr")
        self.entrer(self.compte("sans@x.fr", "voir_utilisateurs"))
        self.assertEqual(self.client.post(reverse("export_compte", args=[cible.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("export_exterieur", args=[1])).status_code, 403)
        self.assertEqual(self.client.get(reverse("export_profil")).status_code, 405)
        self.entrer(cible)
        corps = self.client.post(reverse("export_profil")).content.decode()
        self.assertIn("cible@x.fr", corps)
        self.assertEqual(Journal.objects.filter(action__startswith="Export des données").count(), 1)

    def test_export_exterieur(self):
        from planning.models import Exterieur

        ext = Exterieur.objects.create(nom="Dupont", email="d@x.fr")
        Exterieur.objects.create(nom="Autre", email="a@x.fr")
        self.entrer(self.compte("rh@x.fr", "exporter_donnees"))
        corps = self.client.post(reverse("export_exterieur", args=[ext.pk])).content.decode()
        self.assertIn("d@x.fr", corps)
        self.assertNotIn("a@x.fr", corps)

    def test_export_signalements(self):
        orgue = Orgue.objects.create(nom="O", lieu=Lieu.objects.create(nom="L"))
        cible = self.compte("cible@x.fr")
        Signalement.objects.create(orgue=orgue, auteur=cible, nom="Zed", texte="cornement", notes="vu")
        Signalement.objects.create(orgue=orgue, auteur=self.compte("b@x.fr"), texte="autrui")
        self.entrer(self.compte("rh@x.fr", "exporter_donnees"))
        corps = self.client.post(reverse("export_compte", args=[cible.pk])).content.decode()
        for attendu in ("Zed", "cornement", "vu"):
            self.assertIn(attendu, corps)
        self.assertNotIn("autrui", corps)


class DepartTests(Base):
    def monter(self):
        from planning.models import Absence, Exterieur, Fonction, Lien, Office, Poste, TypeOffice

        cible = self.compte("cible@x.fr", "voir_utilisateurs")
        cible.prenom, cible.nom, cible.telephone = "Zoé", "Martin", "0611111111"
        cible.save()
        ext = Exterieur.objects.create(nom="Dupont", email="d@x.fr", telephone="0622222222")
        debut = timezone.make_aware(datetime(2030, 1, 1))
        office = Office.objects.create(type=TypeOffice.objects.get_or_create(nom="Messe")[0], debut=debut, fin=debut + timedelta(hours=1))
        fonction = Fonction.objects.create(nom="Chef")
        poste = Poste.objects.create(office=office, fonction=fonction, personne=cible)
        poste_ext = Poste.objects.create(office=office, fonction=fonction, exterieur=ext)
        Absence.objects.create(personne=cible, debut=debut, fin=debut + timedelta(days=1), motif="opération")
        Notification.objects.create(destinataire=cible, texte="Bonjour")
        orgue = Orgue.objects.create(nom="Grand orgue", lieu=Lieu.objects.create(nom="Église"))
        demande = Reservation.objects.create(orgue=orgue, debut=debut, fin=debut + timedelta(hours=1), personne=cible, email="cible@x.fr", contact="Zoé", note="secret")
        return cible, ext, poste, poste_ext, demande

    def passer(self):
        """Les offices de `monter` ont eu lieu : plus rien à venir pour l'extérieur."""
        debut = timezone.now() - timedelta(days=30)
        Office.objects.update(debut=debut, fin=debut + timedelta(hours=1))

    def test_page_d_une_personne_et_droits_de_ses_boutons(self):
        cible = self.compte("cible@x.fr")
        adresse = reverse("utilisateur_voir", args=[cible.pk])
        self.entrer(self.compte("rien@x.fr"))
        self.assertEqual(self.client.get(adresse).status_code, 403)
        lecteur = self.compte("voir@x.fr", "voir_utilisateurs")
        self.entrer(lecteur)
        page = self.client.get(adresse)
        for nom in ("utilisateur_modifier", "utilisateur_activer", "depart_compte", "export_compte"):
            self.assertNotContains(page, reverse(nom, args=[cible.pk]))
        self.assertContains(self.client.get(reverse("utilisateurs")), adresse)
        self.entrer(self.compte("rh@x.fr", "voir_utilisateurs", "desactiver_utilisateur", "effacer_donnees_personne"))
        page = self.client.get(adresse)
        self.assertContains(page, 'class="b al" href="%s">Anonymiser</a>' % reverse("depart_compte", args=[cible.pk]))
        self.assertNotContains(self.client.get(reverse("utilisateurs")), reverse("depart_compte", args=[cible.pk]))
        reponse = self.client.post(reverse("utilisateur_activer", args=[cible.pk]), {"actif": "0", "voir": "1"})
        self.assertRedirects(reponse, adresse)

    def test_depart_compte_anonymise_et_garde_l_historique(self):
        from planning.models import Absence

        cible, ext, poste, _poste_ext, demande = self.monter()
        Reservation.objects.filter(pk=demande.pk).update(suivi="note de suivi")
        sig = Signalement.objects.create(orgue=demande.orgue, auteur=cible, nom="Martin", texte="secret", notes="n")
        gestion = self.compte("rh@x.fr", "effacer_donnees_personne", "voir_utilisateurs", "voir_utilisateurs")
        self.entrer(gestion)
        adresse = reverse("depart_compte", args=[cible.pk])
        self.assertEqual(self.client.get(adresse).status_code, 200)
        self.client.post(adresse)  # sans case cochée : rien
        cible.refresh_from_db()
        self.assertEqual(cible.nom, "Martin")
        self.client.post(adresse, {"confirme": "1"})
        cible.refresh_from_db()
        self.assertEqual((cible.prenom, cible.nom, cible.telephone, cible.is_active), ("", "Ancien membre", "", False))
        self.assertNotIn("cible", cible.email)
        self.assertFalse(cible.has_usable_password())
        self.assertFalse(Absence.objects.exists() or Notification.objects.filter(destinataire=cible).exists())
        poste.refresh_from_db()
        self.assertEqual(poste.personne, cible)
        self.assertEqual(str(poste.personne).strip(), "Ancien membre")
        demande.refresh_from_db()
        self.assertEqual((demande.email, demande.contact, demande.note), ("", "", ""))
        journal = Journal.objects.get(action="Départ d'une personne")
        sig.refresh_from_db()
        self.assertEqual((sig.nom, sig.texte, sig.notes), ("", "(utilisateur effacé)", ""))
        self.assertEqual(demande.suivi, "")
        for interdit in ("Martin", "cible@x.fr", "0611111111", "opération"):
            self.assertNotIn(interdit, f"{journal.cible} {journal.detail} {journal.acteur}")

    def test_depart_exterieur(self):
        from planning.models import Exterieur

        _cible, ext, _p, poste_ext, _d = self.monter()
        self.passer()
        self.entrer(self.compte("rh@x.fr", "effacer_donnees_personne"))
        self.client.post(reverse("depart_exterieur", args=[ext.pk]), {"confirme": "1"})
        ext = Exterieur.objects.get(pk=ext.pk)
        self.assertEqual((ext.nom, ext.email, ext.telephone), ("Ancien membre", "", ""))
        poste_ext.refresh_from_db()
        self.assertEqual(poste_ext.exterieur, ext)

    def test_depart_sans_nom_ni_coordonnees_au_journal(self):
        cible, ext, *_ = self.monter()
        self.passer()
        self.entrer(self.compte("rh@x.fr", "effacer_donnees_personne", "voir_utilisateurs"))
        Journal.objects.all().delete()
        Instance.objects.update(journal_niveau=Journal.Niveau.DEBUG)  # le plus bavard : la fiche modifiée y figure
        self.client.post(reverse("depart_compte", args=[cible.pk]), {"confirme": "1"})
        self.client.post(reverse("depart_exterieur", args=[ext.pk]), {"confirme": "1"})
        lignes = [f"{j.cible} {j.detail}" for j in Journal.objects.all()]
        self.assertTrue(any("nom" in l for l in lignes))  # le changement reste inscrit, sans ses valeurs
        for interdit in ("Zoé", "Martin", "cible@x.fr", "0611111111", "Dupont", "d@x.fr", "0622222222"):
            self.assertNotIn(interdit, " ".join(lignes))

    def test_supprimer_un_exterieur_deja_utilise_l_anonymise(self):
        _cible, ext, _p, poste_ext, _d = self.monter()
        self.passer()
        adresse = reverse("exterieur_supprimer", args=[ext.pk])
        self.entrer(self.compte("sans@x.fr", "gerer_exterieurs"))
        for reponse in (self.client.get(adresse), self.client.post(adresse, {"confirme": "1"})):
            self.assertContains(reponse, "a déjà servi", status_code=403)
        self.entrer(self.compte("efface@x.fr", "effacer_donnees_personne"))
        self.assertEqual(self.client.post(adresse, {"confirme": "1"}).status_code, 403)
        self.entrer(self.compte("rh@x.fr", "gerer_exterieurs", "effacer_donnees_personne"))
        page = self.client.get(adresse)
        self.assertContains(page, "anonymisée")
        self.client.post(adresse)  # case non cochée, ou fiche servie depuis l'ouverture de la confirmation : rien
        ext.refresh_from_db()
        self.assertEqual(ext.nom, "Dupont")
        self.assertRedirects(self.client.post(adresse, {"confirme": "1"}), reverse("exterieurs"))
        poste_ext.refresh_from_db()
        self.assertEqual((poste_ext.exterieur, poste_ext.exterieur.nom), (ext, "Ancien membre"))
        self.assertEqual(list(self.client.get(reverse("exterieurs")).context["exterieurs"]), [])

    def test_exterieur_attendu_se_libere_avant_de_se_supprimer(self):
        _cible, ext, poste, poste_ext, demande = self.monter()
        commun = {"orgue": demande.orgue, "exterieur": ext}
        ancien, futur = timezone.now() - timedelta(days=30), demande.debut + timedelta(days=1)
        passee = Reservation.objects.create(debut=ancien, fin=ancien + timedelta(hours=1), acceptee=True, **commun)
        refusee = Reservation.objects.create(debut=futur, fin=futur + timedelta(hours=1), refusee=True, **commun)
        attente = Reservation.objects.create(debut=futur, fin=futur + timedelta(hours=1), **commun)
        self.entrer(self.compte("rh@x.fr", "gerer_exterieurs", "effacer_donnees_personne"))
        adresse = reverse("exterieur_supprimer", args=[ext.pk])
        page = self.client.get(adresse)
        self.assertContains(page, "Affectations à venir : 1.")
        self.assertContains(page, "Réservations d'orgue à venir : 1.")
        for chemin in (adresse, reverse("depart_exterieur", args=[ext.pk])):
            self.client.post(chemin, {"confirme": "1"})  # suppression bloquée
        self.assertContains(self.client.post(adresse, {"liberer": "1"}), "Cochez la case")
        ext.refresh_from_db()
        poste_ext.refresh_from_db()
        self.assertEqual((ext.nom, poste_ext.exterieur), ("Dupont", ext))
        self.assertTrue(Reservation.objects.filter(pk=attente.pk).exists())
        self.assertRedirects(self.client.post(adresse, {"liberer": "1", "confirme": "1"}), adresse)
        poste_ext.refresh_from_db()
        self.assertEqual((poste_ext.titulaire, poste_ext.confirme), (None, False))
        poste.refresh_from_db()
        self.assertIsNotNone(poste.personne)  # les autres gardent leur place
        self.assertEqual(set(Reservation.objects.filter(exterieur=ext)), {passee, refusee})
        self.assertTrue(Reservation.objects.filter(pk=demande.pk).exists())
        self.client.post(adresse, {"liberer": "1", "confirme": "1"})  # envoyé deux fois
        ext.refresh_from_db()
        self.assertEqual(ext.nom, "Dupont")
        self.assertRedirects(self.client.post(adresse, {"confirme": "1"}), reverse("exterieurs"))
        passee.refresh_from_db()
        self.assertEqual((passee.exterieur, passee.exterieur.nom), (ext, "Ancien membre"))

    def test_reservation_seule_bloque_aussi_la_suppression(self):
        _cible, ext, _p, _poste, demande = self.monter()
        self.passer()
        Reservation.objects.filter(pk=demande.pk).update(personne=None, exterieur=ext, acceptee=True)
        self.entrer(self.compte("rh@x.fr", "gerer_exterieurs", "effacer_donnees_personne"))
        self.client.post(reverse("exterieur_supprimer", args=[ext.pk]), {"confirme": "1"})
        ext.refresh_from_db()
        self.assertEqual(ext.nom, "Dupont")

    def test_liberer_deux_fois_n_efface_pas_une_fiche_devenue_libre(self):
        _cible, ext, _p, poste_ext, _d = self.monter()
        self.entrer(self.compte("rh@x.fr", "gerer_exterieurs", "effacer_donnees_personne"))
        adresse = reverse("exterieur_supprimer", args=[ext.pk])
        for _fois in range(2):
            self.assertRedirects(self.client.post(adresse, {"liberer": "1", "confirme": "1"}), adresse)
            self.assertTrue(Exterieur.objects.filter(pk=ext.pk, nom="Dupont").exists())
        poste_ext.refresh_from_db()
        self.assertIsNone(poste_ext.titulaire)
        self.client.post(adresse)
        self.assertFalse(Exterieur.objects.filter(pk=ext.pk).exists())

    def test_liberer_prend_les_affectations_avant_les_orgues(self):
        _cible, ext, _p, _poste, _d = self.monter()
        self.entrer(self.compte("rh@x.fr", "gerer_exterieurs", "effacer_donnees_personne"))
        with CaptureQueriesContext(connection) as requetes:
            self.client.post(reverse("exterieur_supprimer", args=[ext.pk]), {"liberer": "1", "confirme": "1"})
        verrous = [q["sql"] for q in requetes if "FOR UPDATE" in q["sql"]]
        self.assertIn('FROM "socle_instance"', verrous[0])
        self.assertIn('FROM "orgues_orgue"', verrous[1])

    def test_supprimer_un_exterieur_jamais_utilise_l_efface(self):
        neuf = Exterieur.objects.create(nom="Jamais venu")
        adresse = reverse("exterieur_supprimer", args=[neuf.pk])
        self.entrer(self.compte("sans@x.fr", "gerer_exterieurs"))
        self.assertContains(self.client.get(adresse), "jamais servi")
        self.assertTrue(Exterieur.objects.filter(pk=neuf.pk).exists())
        self.assertRedirects(self.client.post(adresse), reverse("exterieurs"))
        self.assertFalse(Exterieur.objects.filter(pk=neuf.pk).exists())

    def test_fiche_anonymisee_reconnue_dans_chaque_langue(self):
        garde = Exterieur.objects.create(nom="Ancien membre", telephone="0600000000")
        for langue in ("fr", "en", "de"):
            Instance.objects.update(langue=langue)
            anonymiser(Exterieur.objects.create(nom="Dupont", email="d@x.fr"))
        self.assertEqual(list(Exterieur.presents()), [garde])

    def test_depart_refuse(self):
        cible, ext, *_ = self.monter()
        self.entrer(self.compte("sans@x.fr", "voir_utilisateurs"))
        self.assertEqual(self.client.post(reverse("depart_compte", args=[cible.pk]), {"confirme": "1"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("depart_exterieur", args=[ext.pk]), {"confirme": "1"}).status_code, 403)
        moi = self.compte("moi@x.fr", "effacer_donnees_personne")
        self.entrer(moi)
        self.assertEqual(self.client.post(reverse("depart_compte", args=[moi.pk]), {"confirme": "1"}).status_code, 403)
        sup = self.compte("sup@x.fr", "attribuer_droits")  # droits que `moi` n'a pas
        self.assertEqual(self.client.post(reverse("depart_compte", args=[sup.pk]), {"confirme": "1"}).status_code, 403)
        cible.refresh_from_db()
        self.assertEqual(cible.nom, "Martin")

    def test_depart_dernier_administrateur_refuse(self):
        admin = self.compte("adm@x.fr")
        admin.is_superuser = True
        admin.save()
        self.entrer(self.compte("rh@x.fr", "effacer_donnees_personne"))
        self.client.post(reverse("depart_compte", args=[admin.pk]), {"confirme": "1"})
        admin.refresh_from_db()
        self.assertTrue(admin.is_active)


class JetonsJournalServeurTests(TestCase):
    def test_jetons_masques_dans_le_journal_serveur(self):
        import io
        import logging
        from types import SimpleNamespace

        from socle.masque import MasquerJetons

        console = next(h for h in logging.getLogger().handlers if any(isinstance(f, MasquerJetons) for f in h.filters))
        jeton = "SeCrEt-123_abc"
        chemins = (
            f"/planning/access/{jeton}/offer/3/",
            f"/planning/feed/{jeton}.ics",
            f"/organs/report/{jeton}/",
            f"/password/set/MQ/{jeton}/",
        )
        with mock.patch.object(console, "stream", io.StringIO()) as sortie:
            for chemin in chemins:
                try:
                    raise ValueError(f"échec sur {chemin}")
                except ValueError:
                    logging.getLogger("django.request").error("Internal Server Error: %s", chemin, exc_info=True)
            logging.getLogger("django.security.csrf").warning("Forbidden (%s): %s", "CSRF", chemins[2])
            requete = SimpleNamespace(resolver_match=SimpleNamespace(kwargs={"jeton": jeton}))
            logging.getLogger("django.request").error("jeton %s inconnu", jeton, extra={"request": requete})
        self.assertNotIn(jeton, sortie.getvalue())
        self.assertIn("/planning/feed/***.ics", sortie.getvalue())
        self.assertIn("/planning/access/***/offer/3/", sortie.getvalue())
        self.assertIn("/organs/report/***/", sortie.getvalue())


class SessionsHacheesTests(Base):
    def test_la_base_ne_contient_pas_la_cle(self):
        from django.conf import settings
        from django.contrib.sessions.models import Session

        from socle.sessions import SessionStore, empreinte

        self.entrer(self.compte("ana@exemple.org"))
        cle = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        self.assertEqual(list(Session.objects.values_list("session_key", flat=True)), [empreinte(cle)])
        self.assertEqual(self.client.get(reverse("profil")).status_code, 200)
        self.assertFalse(SessionStore(empreinte(cle)).load())  # lire la base ne suffit pas

        session = SessionStore(cle)
        session.cycle_key()
        self.assertFalse(SessionStore().exists(cle))
        self.assertTrue(SessionStore().exists(session.session_key))
        self.client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key
        self.client.post(reverse("deconnexion"))
        self.assertFalse(Session.objects.exists())


class EntetesTests(Base):
    def test_politique_de_contenu_appliquee_par_defaut_signalee_sur_demande(self):
        url = reverse("connexion")
        self.assertTrue(settings.CSP_BLOQUANTE)
        with self.settings(CSP_BLOQUANTE=False):
            reponse = self.client.get(url)
        politique = reponse["Content-Security-Policy-Report-Only"]
        script = next(p for p in politique.split("; ") if p.startswith("script-src"))
        self.assertIn("'nonce-", script)
        self.assertNotIn("'unsafe-inline'", script)
        self.assertNotIn("Content-Security-Policy", reponse)
        self.assertNotIn("Strict-Transport-Security", reponse)
        reponse = self.client.get(url)
        self.assertNotEqual(reponse["Content-Security-Policy"], self.client.get(url)["Content-Security-Policy"])
        self.assertIn("'nonce-", reponse["Content-Security-Policy"])
        self.assertNotIn("Content-Security-Policy-Report-Only", reponse)

    def test_politique_d_une_vue_conservee(self):
        vue = politique_de_contenu(lambda r: HttpResponse(headers={"Content-Security-Policy": "sandbox"}))
        reponse = vue(RequestFactory().get("/"))
        self.assertEqual(reponse["Content-Security-Policy"], "sandbox")
        self.assertNotIn("Content-Security-Policy-Report-Only", reponse)

    def test_https_eteint_par_defaut_et_reserve_aux_adresses_https(self):
        def reglages(**env):
            with mock.patch.dict(os.environ, {"HSTS": "", "REDIRIGER_HTTPS": "", **env}):
                r = runpy.run_path(str(settings.BASE_DIR / "config/settings.py"))
            return r.get("SECURE_HSTS_SECONDS", 0), r.get("SECURE_SSL_REDIRECT", False)

        demande = {"HSTS": "3600", "REDIRIGER_HTTPS": "1"}
        self.assertEqual(reglages(URL_PUBLIQUE="https://exemple.org"), (0, False))
        self.assertEqual(reglages(URL_PUBLIQUE="https://exemple.org", **demande), (3600, True))
        self.assertEqual(reglages(URL_PUBLIQUE="http://exemple.org", **demande), (0, False))

    def test_seul_le_domaine_public_est_accepte(self):
        for url, hote in (("https://lmp.exemple.org", "lmp.exemple.org"), ("http://localhost:8000", "localhost")):
            with mock.patch.dict(os.environ, {"URL_PUBLIQUE": url}):
                self.assertEqual(runpy.run_path(str(settings.BASE_DIR / "config/settings.py"))["ALLOWED_HOSTS"], [hote])
        with override_settings(ALLOWED_HOSTS=["lmp.exemple.org"]):
            # Pages comme fichiers servis sans connexion, dont celui du contrôle de santé.
            for chemin in ("/login/", "/favicon.ico"):
                for hote in ("localhost:8000", "127.0.0.1:8000", "inconnu.example"):
                    self.assertEqual(self.client.get(chemin, headers={"host": hote}).status_code, 400, (chemin, hote))
            self.assertEqual(self.client.get("/favicon.ico", headers={"host": "lmp.exemple.org"}).status_code, 200)


class DebitParAdresseTests(Base):
    def adresse(self, proxys, chaine, distante="10.0.0.1"):
        with self.settings(PROXYS_DE_CONFIANCE=proxys):
            return debit.adresse(RequestFactory().get("/", REMOTE_ADDR=distante, HTTP_X_FORWARDED_FOR=chaine))

    def test_une_adresse_forgee_n_est_pas_crue(self):
        self.assertEqual(self.adresse(0, "1.2.3.4"), "10.0.0.1")  # sans proxy, l'en-tête est ignoré
        self.assertEqual(self.adresse(1, "1.2.3.4, 203.0.113.7"), "203.0.113.7")  # seul l'ajout du proxy compte
        self.assertEqual(self.adresse(2, "1.2.3.4, 203.0.113.7, 10.0.0.2"), "203.0.113.7")
        self.assertEqual(self.adresse(2, "203.0.113.7"), "10.0.0.1")  # chaîne trop courte
        self.assertEqual(self.adresse(1, "n'importe quoi"), "10.0.0.1")
        self.assertEqual(self.adresse(1, "2001:db8::1"), self.adresse(1, "2001:db8::ffff"))

    @patch.object(debit, "ECHECS_MAX", 3)
    def test_connexion_bloquee_par_adresse(self):
        compte = self.compte("ip@exemple.org")

        def essai(email, mdp, forgee, reelle="203.0.113.7"):
            with self.settings(PROXYS_DE_CONFIANCE=1):
                return self.client.post(reverse("connexion"), {"username": email, "password": mdp}, HTTP_X_FORWARDED_FOR=f"{forgee}, {reelle}")

        for i in range(3):  # des comptes différents, des adresses inventées différentes
            essai(f"inconnu{i}@exemple.org", "faux", f"1.1.1.{i}")
        self.assertContains(essai(compte.email, MDP, "9.9.9.9"), "Trop d&#x27;essais")
        self.assertEqual(essai(compte.email, MDP, "9.9.9.9", "198.51.100.2").status_code, 302)

    @avec_mail()  # sans envoi d'e-mails, la page n'a pas de formulaire
    @patch("socle.views.OUBLIS_MAX", 2)
    def test_mot_de_passe_oublie_limite(self):
        for _i in range(2):
            self.assertEqual(self.client.post(reverse("password_reset"), {"email": "x@exemple.org"}).status_code, 302)
        self.assertContains(self.client.post(reverse("password_reset"), {"email": "y@exemple.org"}), "Trop de demandes")


class SauvegardeTests(TransactionTestCase):
    """Aller-retour réel (pg_dump, pg_restore, psql) : hors transaction de test."""

    PHRASE = "une phrase assez longue"

    def setUp(self):
        temporaire = tempfile.TemporaryDirectory()
        self.addCleanup(temporaire.cleanup)
        self.dossier, self.medias = Path(temporaire.name, "depot"), Path(temporaire.name, "medias")
        self.dossier.mkdir()
        self.medias.mkdir()
        reglages_temporaires = override_settings(DOSSIER_SAUVEGARDES=str(self.dossier), MEDIA_ROOT=str(self.medias))
        reglages_temporaires.enable()
        self.addCleanup(reglages_temporaires.disable)
        ReglageSauvegarde.charger()
        self.local = EmplacementSauvegarde.objects.create(mode="local")

    def restaurer(self, *arguments, phrase=PHRASE):
        sortie = StringIO()
        commande = "socle.management.commands.restore"
        with patch(f"{commande}.sys.stdin") as clavier, patch("builtins.input", return_value="RESTAURER"), patch(f"{commande}.getpass", return_value=phrase):
            clavier.isatty.return_value = True
            call_command("restore", *arguments, stdout=sortie, stderr=sortie)
        return sortie.getvalue()

    def ajouter_webdav(self, **champs):
        webdav = EmplacementSauvegarde(mode="webdav", url="https://nuage.exemple.org/dav/d", identifiant="u", **champs)
        webdav.definir_mot_de_passe("secret")
        webdav.save()
        return webdav

    def test_aller_retour_mauvaise_phrase_et_fichier_abime(self):
        (self.medias / "partitions").mkdir()
        gros = os.urandom(2 * sauvegarde.BLOC + 5)
        (self.medias / "partitions/a.pdf").write_bytes(gros)
        Lieu.objects.create(nom="Avant")
        Session.objects.create(session_key="s", session_data="x", expire_date=timezone.now())
        nom = sauvegarde.nouvelle_phrase(self.PHRASE)
        self.assertEqual(sauvegarde.lister(self.local), [nom])
        fichier = self.dossier / nom
        contenu = fichier.read_bytes()
        self.assertNotIn(b"Avant", contenu)
        self.assertNotIn(self.PHRASE, ReglageSauvegarde.charger().cle)

        Lieu.objects.create(nom="Après")
        (self.medias / "partitions/a.pdf").write_bytes(b"neuf")
        (self.medias / "apres.txt").write_text("x")
        bloc = sauvegarde.BLOC + 16
        debut = sauvegarde.ENTETE
        abimes = {
            "tronqué au bloc": contenu[: debut + 2 * bloc],
            "tronqué": contenu[:-1],
            "altéré": contenu[:-1] + bytes([contenu[-1] ^ 1]),
            "réordonné": contenu[:debut] + contenu[debut + bloc : debut + 2 * bloc] + contenu[debut : debut + bloc] + contenu[debut + 2 * bloc :],
        }
        for cas, octets in {**abimes, "mauvaise phrase": contenu}.items():
            with self.subTest(cas), self.assertRaises(sauvegarde.ErreurSauvegarde):
                fichier.write_bytes(octets)
                sauvegarde.restaurer(fichier, "pas la bonne phrase" if cas == "mauvaise phrase" else self.PHRASE)
        self.assertEqual(Lieu.objects.filter(nom="Après").count(), 1)
        self.assertEqual((self.medias / "partitions/a.pdf").read_bytes(), b"neuf")

        fichier.write_bytes(contenu)
        self.assertIn("à refaire", self.restaurer(nom))
        self.assertEqual(list(Lieu.objects.values_list("nom", flat=True).filter(nom__in=["Avant", "Après"])), ["Avant"])
        self.assertFalse(Session.objects.exists())
        self.assertEqual((self.medias / "partitions/a.pdf").read_bytes(), gros)
        self.assertEqual(sorted(p.name for p in self.medias.iterdir()), [sauvegarde.SUSPENDUS, "partitions"])
        self.assertIsNone(ReglageSauvegarde.charger().en_cours_depuis)

    def test_acces_des_assistants_jamais_restaures(self):
        compte = Utilisateur.objects.create(email="chef@exemple.org", is_superuser=True)
        application = Application.objects.create(name="Assistant", client_type="public", authorization_grant_type="authorization-code")
        commun = {"user": compte, "application": application}
        demain = timezone.now() + timedelta(days=1)
        acces = AccessToken.objects.create(token="a", expires=demain, scope="read", **commun)
        RefreshToken.objects.create(token="r", access_token=acces, **commun)
        Grant.objects.create(code="g", expires=demain, redirect_uri="https://assistant.example/", scope="read", **commun)
        vrai = sauvegarde.postgresql

        def ancien(programme, *arguments, **env):
            return vrai(programme, *(a for a in arguments if "oauth2_provider" not in a), **env)

        with patch("socle.sauvegarde.postgresql", ancien):
            ancienne = sauvegarde.nouvelle_phrase(self.PHRASE)
        copie = self.dossier.parent / ancienne
        copie.write_bytes((self.dossier / ancienne).read_bytes())
        actuelle = sauvegarde.nouvelle_phrase(self.PHRASE)

        def restants():
            return [modele.objects.count() for modele in (Grant, RefreshToken, AccessToken)]

        with patch("socle.management.commands.restore.tout_retirer"):
            self.restaurer(str(self.dossier / actuelle))
            self.assertEqual(restants(), [0, 0, 0])  # absents de la sauvegarde
            self.restaurer(str(copie))
            self.assertEqual(restants(), [1, 1, 1])  # sauvegarde d'avant : ils y sont
        self.assertIn("autoriser les siens de nouveau", self.restaurer(str(copie)))
        self.assertEqual(restants(), [0, 0, 0])
        self.assertTrue(Application.objects.filter(pk=application.pk).exists())

    def test_purge_echec_et_changement_de_phrase(self):
        ancienne = self.dossier / "lmp-20200101-000000.sauvegarde"
        partiel = self.dossier / "lmp-20200101-000000.sauvegarde.partiel"
        autre = self.dossier / "autre.txt"
        for f in (ancienne, partiel, autre):
            f.write_text("x")
        self.assertEqual(sauvegarde.lister(self.local), [ancienne.name])
        with self.assertRaises(sauvegarde.ErreurSauvegarde):
            sauvegarde.nouvelle_phrase("courte")
        with patch("socle.sauvegarde.postgresql", side_effect=OSError("disque plein")), self.assertRaises(sauvegarde.ErreurSauvegarde):
            sauvegarde.nouvelle_phrase(self.PHRASE)
        reglage = ReglageSauvegarde.charger()
        self.local.refresh_from_db()
        self.assertEqual((reglage.cle, reglage.en_cours_depuis), ("", None))
        self.assertIn("disque plein", self.local.echec)
        self.assertTrue(ancienne.exists())

        # Conservation 0 : la nouvelle phrase efface quand même les anciennes, illisibles avec elle.
        EmplacementSauvegarde.objects.update(conservation_jours=0)
        vrai, au_dump = sauvegarde.postgresql, []

        def espion(*args, **kwargs):
            au_dump.append(ReglageSauvegarde.charger().cle)
            return vrai(*args, **kwargs)

        with patch("socle.sauvegarde.postgresql", side_effect=espion):
            sauvegarde.nouvelle_phrase(self.PHRASE)
        self.assertEqual(au_dump[0], ReglageSauvegarde.charger().cle)  # la base sauvegardée porte la nouvelle clé
        self.assertTrue(au_dump[0])
        self.assertEqual([ancienne.exists(), partiel.exists(), autre.exists()], [False, False, True])
        self.local.refresh_from_db()
        self.assertEqual((self.local.echec, self.local.a_vider), ("", False))

        ancienne.write_text("x")
        EmplacementSauvegarde.objects.update(conservation_jours=30)
        self.assertFalse(sauvegarde.est_due(ReglageSauvegarde.charger()))
        sauvegarde.sauvegarder()
        self.assertFalse(ancienne.exists())

        ReglageSauvegarde.objects.update(en_cours_depuis=timezone.now())
        with self.assertRaises(sauvegarde.ErreurSauvegarde):
            sauvegarde.sauvegarder()

    def test_adresse_webdav_accentuee(self):
        webdav = sauvegarde.WebDAV("https://nuage.example/dav/Sauvegardes équipe%20a", "u", "m")
        self.assertEqual(webdav.url, "https://nuage.example/dav/Sauvegardes%20%C3%A9quipe%20a/")

    def test_lancement_seulement_si_due(self):
        with patch("socle.sauvegarde.subprocess.Popen") as lancer:
            sauvegarde.lancer_si_due()  # pas de phrase
            lancer.assert_not_called()
            ReglageSauvegarde.objects.update(cle="x", frequence_jours=3)
            EmplacementSauvegarde.objects.update(reussie_le=timezone.now() - timedelta(days=2))
            sauvegarde.lancer_si_due()
            lancer.assert_not_called()
            ReglageSauvegarde.objects.update(frequence_jours=2)
            sauvegarde.lancer_si_due()
            lancer.assert_called_once()

    def test_lancement_automatique_muet_et_espace_apres_un_echec(self):
        def si_due():
            sortie = StringIO()
            call_command("backup", "--if-due", stdout=sortie, stderr=sortie)
            return sortie.getvalue()

        Utilisateur.objects.create(email="chef@exemple.org", is_superuser=True)
        self.assertEqual(si_due(), "")  # rien de configuré
        sauvegarde.nouvelle_phrase(self.PHRASE)
        EmplacementSauvegarde.objects.update(reussie_le=None)
        with override_settings(DEMO=True):
            self.assertEqual(si_due(), "")
        ReglageSauvegarde.objects.update(en_cours_depuis=timezone.now())
        self.assertEqual(si_due(), "")
        ReglageSauvegarde.objects.update(en_cours_depuis=None)

        with patch.object(sauvegarde, "destination", side_effect=ConnectionResetError(104, "reset")) as essais:
            with self.assertRaises(CommandError):
                si_due()
            self.assertEqual(si_due(), "")  # pas de nouvel essai avant le délai
            self.assertEqual(essais.call_count, 1)
            EmplacementSauvegarde.objects.update(echec_le=timezone.now() - sauvegarde.DELAI_NOUVEL_ESSAI)
            with patch("socle.sauvegarde.localdate", return_value=timezone.localdate(timezone.now() - sauvegarde.DELAI_NOUVEL_ESSAI)):
                with self.assertRaises(CommandError):
                    si_due()
            self.assertEqual(essais.call_count, 2)
        self.assertEqual(Notification.objects.count(), 1)  # un seul avis ce jour-là

    def test_destination_injoignable_en_mots_clairs(self):
        webdav = self.ajouter_webdav()
        for panne, attendu in (
            (urllib.error.HTTPError("u", 401, "Unauthorized", {}, None), "mot de passe est refusé : corrigez-les"),
            (urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None), "consultez son journal (HTTP 502)"),
            (urllib.error.URLError(socket.gaierror(-2, "inconnu")), "l'adresse est introuvable"),
            (urllib.error.URLError(ssl.SSLCertVerificationError("auto-signé")), "certificat"),
            (ConnectionResetError(104, "reset"), "injoignable"),
        ):
            with self.subTest(attendu), patch("urllib.request.OpenerDirector.open", side_effect=panne):
                with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, attendu):
                    sauvegarde.lister(webdav)

    def test_un_echec_n_empeche_pas_les_autres_et_ne_purge_rien_chez_lui(self):
        webdav = self.ajouter_webdav(conservation_jours=5)
        distant = Path(self.medias.parent, "distant")
        distant.mkdir()
        vieille = f"lmp-{timezone.localtime() - timedelta(days=10):%Y%m%d-%H%M%S}.sauvegarde"
        depots, pannes = {"local": sauvegarde.Local(), "webdav": sauvegarde.Local()}, set()
        depots["webdav"].dossier = distant

        def destination(emplacement):
            if emplacement.mode in pannes:
                raise ConnectionResetError(104, "reset")
            return depots[emplacement.mode]

        def etat():
            return [(self.dossier / vieille).exists(), (distant / vieille).exists()]

        with patch.object(sauvegarde, "destination", side_effect=destination), patch.object(sauvegarde, "_ecrire", wraps=sauvegarde._ecrire) as ecrire:
            sauvegarde.nouvelle_phrase(self.PHRASE)
            self.assertEqual(ecrire.call_count, 1)  # une seule archive pour deux emplacements
            self.assertEqual([p.name for p in self.dossier.iterdir()], [p.name for p in distant.iterdir()])
            for dossier in (self.dossier, distant):
                (dossier / vieille).write_text("x")

            # En panne, un emplacement garde tout, même au-delà de sa conservation.
            pannes.add("webdav")
            with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, "WebDAV : "):
                sauvegarde.sauvegarder()
            self.assertEqual(etat(), [True, True])
            self.local.refresh_from_db()
            webdav.refresh_from_db()
            self.assertEqual([self.local.echec_le, self.local.echec], [None, ""])
            self.assertIn("injoignable", webdav.echec)
            self.assertIsNotNone(webdav.reussie_le)
            texte = sauvegarde.alerte(ReglageSauvegarde.charger())
            self.assertIn("WebDAV", texte)
            self.assertNotIn("Dossier du serveur", texte)

            # Chacun sa conservation : 30 jours ici, 5 là.
            pannes.clear()
            sauvegarde.sauvegarder()
            self.assertEqual(etat(), [True, False])

            # Phrase changée pendant une panne : l'ancienne sauvegarde reste jusqu'à la première réussite.
            pannes.add("webdav")
            (distant / vieille).write_text("x")
            cle = ReglageSauvegarde.charger().cle
            with self.assertRaises(sauvegarde.ErreurSauvegarde):
                sauvegarde.nouvelle_phrase("une autre phrase longue")
            self.assertNotEqual(ReglageSauvegarde.charger().cle, cle)
            self.assertEqual(etat(), [False, True])
            pannes.clear()
            EmplacementSauvegarde.objects.filter(mode="webdav").update(conservation_jours=0, reussie_le=None, echec_le=timezone.now() - timedelta(hours=7))
            locales = sorted(p.name for p in self.dossier.iterdir())
            self.assertTrue(sauvegarde.est_due(ReglageSauvegarde.charger()))
            nom = sauvegarde.sauvegarder(si_due=True)
            self.assertEqual([p.name for p in distant.iterdir()], [nom])
            self.assertEqual(sorted(p.name for p in self.dossier.iterdir()), locales)  # pas en retard : pas de copie de plus

            # Tout échoue : la phrase ne change pas.
            pannes.update(depots)
            cle = ReglageSauvegarde.charger().cle
            with self.assertRaises(sauvegarde.ErreurSauvegarde):
                sauvegarde.nouvelle_phrase("encore une autre phrase")
            self.assertEqual(ReglageSauvegarde.charger().cle, cle)
            self.assertFalse(EmplacementSauvegarde.objects.filter(a_vider=True).exists())

    def test_liste_a_restaurer_malgre_un_emplacement_injoignable(self):
        self.ajouter_webdav()
        (self.dossier / "lmp-20260101-000000.sauvegarde").write_text("x")
        sortie, erreurs = StringIO(), StringIO()
        with patch("urllib.request.OpenerDirector.open", side_effect=ConnectionResetError(104, "reset")):
            call_command("restore", stdout=sortie, stderr=erreurs)
        self.assertEqual(sortie.getvalue().strip(), "lmp-20260101-000000.sauvegarde  (local)")
        self.assertIn("WebDAV", erreurs.getvalue())

    def test_restauration_interrompue_garde_les_anciens_fichiers(self):
        for nom in ("a.pdf", "b.pdf"):
            (self.medias / nom).write_text("sauvegardé")
        archive = sauvegarde.nouvelle_phrase(self.PHRASE)
        vrai = Path.rename

        def contenus():
            return sorted(p.read_text() for p in self.medias.rglob("*.pdf"))

        for rang in range(1, 5):  # deux anciens à mettre de côté, puis deux nouveaux à mettre en place
            with self.subTest(rang):
                for nom in ("a.pdf", "b.pdf"):
                    (self.medias / nom).write_text(f"ancien {nom}")
                appels = []

                def coupure(chemin, cible):
                    appels.append(chemin)
                    if len(appels) == rang:
                        raise OSError("disque plein")
                    return vrai(chemin, cible)

                with patch.object(Path, "rename", coupure), self.assertRaisesMessage(CommandError, "relancez la même restauration"):
                    self.restaurer(archive)
                self.assertLessEqual({"ancien a.pdf", "ancien b.pdf"}, set(contenus()))
                [anciens] = sauvegarde.anciens_fichiers()
                texte = self.restaurer(archive)
                self.assertIn(f"gardés dans {anciens}", texte)
                self.assertEqual(contenus(), ["sauvegardé"] * 2)
                self.assertEqual(sorted(p.name for p in self.medias.iterdir()), [sauvegarde.SUSPENDUS, "a.pdf", "b.pdf"])

        # Échec avant la fin de la base : rien ne bouge, aucun reste, envois non suspendus.
        sauvegarde.reprendre_envois()
        (self.medias / "a.pdf").write_text("ancien")
        vrai_outil = sauvegarde.postgresql

        def psql_plein(programme, *arguments, **env):
            if programme == "psql":
                raise OSError("disque plein")
            vrai_outil(programme, *arguments, **env)

        with patch.object(sauvegarde, "postgresql", psql_plein), self.assertRaisesMessage(CommandError, "Rien n'a changé"):
            self.restaurer(archive)
        self.assertEqual(sorted(p.name for p in self.medias.iterdir()), ["a.pdf", "b.pdf"])
        self.assertEqual((self.medias / "a.pdf").read_text(), "ancien")

        # Mise à jour de la base en échec : les anciens fichiers restent.
        with patch("socle.management.commands.restore.call_command", side_effect=ValueError("panne")), self.assertRaisesMessage(CommandError, "pas finie"):
            self.restaurer(archive)
        self.assertIn("ancien", contenus())

        with sauvegarde.restauration_unique():
            with self.assertRaisesMessage(CommandError, "déjà en cours"):
                self.restaurer(archive)
            with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, "déjà en cours"):
                sauvegarde.sauvegarder()

    def test_pas_de_sauvegarde_apres_une_restauration_interrompue(self):
        sauvegarde.nouvelle_phrase(self.PHRASE)
        EmplacementSauvegarde.objects.update(reussie_le=None)
        (self.medias / f"{sauvegarde.ANCIENS}x").mkdir()
        with self.assertRaisesMessage(CommandError, "relancez-la jusqu'au bout"):
            call_command("backup")
        sortie = StringIO()
        call_command("backup", "--if-due", stdout=sortie, stderr=sortie)
        self.assertEqual(sortie.getvalue(), "")
        self.assertIn("interrompue", sauvegarde.alerte(ReglageSauvegarde.charger()))
        self.assertEqual(len(sauvegarde.lister(self.local)), 1)

    def test_envois_suspendus_apres_une_restauration(self):
        nom = sauvegarde.nouvelle_phrase(self.PHRASE)
        EmplacementSauvegarde.objects.update(reussie_le=None)
        vieille = self.dossier / "lmp-20200101-000000.sauvegarde"
        vieille.write_text("x")

        # Marque posée avant que la base change, gardée si la suite échoue.
        vrai, au_psql = sauvegarde.postgresql, []

        def espion(programme, *arguments, **env):
            if programme == "psql":
                au_psql.append(bool(sauvegarde.suspension()))
            vrai(programme, *arguments, **env)

        with patch.object(sauvegarde, "postgresql", espion), patch("socle.management.commands.restore.call_command", side_effect=ValueError("panne")), self.assertRaisesMessage(CommandError, "pas finie"):
            self.restaurer(nom)
        self.assertEqual(au_psql, [True])
        self.assertTrue(sauvegarde.suspension())
        with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, "interrompue"):
            sauvegarde.reprendre_envois()

        def interrompre(programme, *arguments, **env):
            if programme == "psql":
                raise KeyboardInterrupt
            vrai(programme, *arguments, **env)

        self.assertIn("SUSPENDUS", self.restaurer(nom))
        sauvegarde.reprendre_envois()
        with patch.object(sauvegarde, "postgresql", interrompre), self.assertRaisesMessage(CommandError, "suspendus"):
            self.restaurer(nom)

        reglage = ReglageSauvegarde.charger()
        self.assertFalse(sauvegarde.est_due(reglage))
        self.assertIn("suspendus", sauvegarde.alerte(reglage))
        with patch.object(sauvegarde, "lancer") as lancer:
            sauvegarde.lancer_si_due()
        lancer.assert_not_called()
        call_command("backup", "--if-due")
        for action in (sauvegarde.sauvegarder, lambda: sauvegarde.nouvelle_phrase("une autre phrase longue")):
            with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, "Reprendre les envois"):
                action()
        self.assertEqual(ReglageSauvegarde.charger().cle, reglage.cle)
        self.assertEqual(sauvegarde.lister(self.local), [nom, vieille.name])
        self.restaurer(nom)  # reste possible

        sauvegarde.reprendre_envois()
        self.assertTrue(sauvegarde.est_due(ReglageSauvegarde.charger()))
        sauvegarde.sauvegarder()
        self.assertFalse(vieille.exists())

    def test_etat_d_un_dossier_quitte_ignore(self):
        webdav = self.ajouter_webdav()
        EmplacementSauvegarde.objects.filter(pk=webdav.pk).update(url="https://nuage.exemple.org/dav/autre")
        for etat in ({"a_vider": True}, {"echec": "refus"}):
            sauvegarde._noter(webdav, **etat)
        webdav.refresh_from_db()
        self.assertEqual((webdav.a_vider, webdav.echec), (False, ""))

    def test_archive_telechargee_gardee_jusqu_a_la_reussite(self):
        (self.medias / "a.pdf").write_text("sauvegardé")
        nom = sauvegarde.nouvelle_phrase(self.PHRASE)
        gardee = self.medias / sauvegarde.ARCHIVE / nom
        with self.assertRaisesMessage(CommandError, "Rien n'a changé"):
            self.restaurer(nom, phrase="pas la bonne phrase")
        self.assertEqual([p.name for p in self.medias.iterdir()], ["a.pdf"])
        with patch("socle.management.commands.restore.call_command", side_effect=ValueError("panne")), self.assertRaisesMessage(CommandError, f"restore {gardee}"):
            self.restaurer(nom)
        self.assertEqual(gardee.read_bytes(), (self.dossier / nom).read_bytes())

        # Exclue des sauvegardes.
        with tempfile.TemporaryDirectory() as travail:
            travail, noms = Path(travail), []
            vrai = tarfile.TarFile.addfile
            with patch.object(tarfile.TarFile, "addfile", lambda a, m, f=None: (noms.append(m.name), vrai(a, m, f))):
                sauvegarde._ecrire(travail / "x", travail, bytes(32), bytes(16))
        self.assertEqual(noms, ["base.dump", "fichiers", "fichiers/a.pdf"])

        (self.dossier / nom).unlink()  # l'emplacement ne l'a plus : la copie suffit
        texte = self.restaurer(str(gardee))
        self.assertIn(f"restore {gardee}", texte)
        self.assertIn("copie d'essai", texte)
        self.assertEqual(sorted(p.name for p in self.medias.iterdir()), [sauvegarde.SUSPENDUS, "a.pdf"])

    def test_liens_refuses_a_la_restauration(self):
        sel = os.urandom(16)
        cle, fichier = sauvegarde.deriver(self.PHRASE, sel), self.dossier / "x"
        for genre in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            with open(fichier, "wb") as sortie:
                chiffreur = sauvegarde.Chiffreur(sortie, cle, sel)
                with tarfile.open(fileobj=chiffreur, mode="w|") as archive:
                    lien = tarfile.TarInfo("fichiers/lien")
                    lien.type, lien.linkname = genre, "base.dump"
                    archive.addfile(lien)
                chiffreur.fermer()
            with self.subTest(genre), self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, "contient un lien"):
                sauvegarde.restaurer(fichier, self.PHRASE)

        # Un fichier en double (lien dur) dans les fichiers envoyés reste restaurable.
        (self.medias / "a.pdf").write_text("a")
        os.link(self.medias / "a.pdf", self.medias / "b.pdf")
        self.restaurer(sauvegarde.nouvelle_phrase(self.PHRASE))
        self.assertEqual((self.medias / "b.pdf").read_text(), "a")

    def instance_neuve(self):
        """Une sauvegarde (un compte, un fichier), puis l'instance vidée comme au premier démarrage. Renvoie son nom et son contenu."""
        cache.clear()
        Instance.objects.get_or_create(pk=1)
        Utilisateur.objects.create(email="chef@exemple.org", prenom="Chef", nom="Test", is_superuser=True)
        (self.medias / "a.pdf").write_text("sauvegardé")
        nom = sauvegarde.nouvelle_phrase(self.PHRASE)
        Utilisateur.objects.all().delete()
        (self.medias / "a.pdf").unlink()
        return nom, (self.dossier / nom).read_bytes()

    def envoyer_en_ligne(self, nom, contenu, phrase=PHRASE):
        self.client.post(reverse("installation_jeton") + "?restore", {"jeton": settings.JETON_INSTALLATION})
        return self.client.post(reverse("installation_restauration"), {"fichier": SimpleUploadedFile(nom, contenu), "phrase": phrase})

    def verifier_neuve(self):
        self.assertFalse(Utilisateur.objects.exists())
        self.assertEqual(list(self.medias.iterdir()), [])
        self.assertEqual(self.client.get(reverse("installation")).status_code, 200)

    def test_restauration_en_ligne(self):
        nom, contenu = self.instance_neuve()
        self.assertRedirects(
            self.client.post(reverse("installation_jeton") + "?restore", {"jeton": settings.JETON_INSTALLATION}), reverse("installation_restauration"))
        reponse = self.envoyer_en_ligne(nom, contenu)
        self.assertRedirects(reponse, reverse("connexion"), fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse("connexion")), "Sauvegarde restaurée")
        self.assertEqual(Utilisateur.objects.get().email, "chef@exemple.org")
        self.assertEqual((self.medias / "a.pdf").read_text(), "sauvegardé")
        self.assertEqual(sorted(p.name for p in self.medias.iterdir()), [sauvegarde.SUSPENDUS, "a.pdf"])
        self.assertIsNone(ReglageSauvegarde.charger().en_cours_depuis)
        journal = str(list(Journal.objects.values()))
        self.assertIn("Sauvegarde restaurée", journal)
        self.assertNotIn(self.PHRASE, journal)
        # Un compte existe : la page est fermée, même avec le jeton.
        self.assertEqual(self.client.get(reverse("installation_restauration")).status_code, 404)
        self.assertEqual(self.envoyer_en_ligne(nom, contenu).status_code, 404)

    def test_restauration_en_ligne_refusee_sans_effet(self):
        nom, contenu = self.instance_neuve()
        cas = {"mauvaise phrase": (contenu, "pas la bonne phrase", "Phrase secrète incorrecte"), "altéré": (contenu[:-1] + bytes([contenu[-1] ^ 1]), self.PHRASE, "Phrase secrète incorrecte"),
               "autre fichier": (b"x" * 100, self.PHRASE, "pas une sauvegarde")}
        for genre, (octets, phrase, message) in cas.items():
            with self.subTest(genre):
                reponse = self.envoyer_en_ligne(nom, octets, phrase)
                self.assertContains(reponse, message)
                self.assertNotContains(reponse, phrase)
                self.verifier_neuve()
        with sauvegarde.restauration_unique():
            self.assertContains(self.envoyer_en_ligne(nom, contenu), "déjà en cours")
        (self.medias / "ancien.pdf").write_text("d'une autre instance")
        self.assertContains(self.envoyer_en_ligne(nom, contenu), "n&#x27;est pas vide")
        self.assertEqual((self.medias / "ancien.pdf").read_text(), "d'une autre instance")
        (self.medias / "ancien.pdf").unlink()
        self.verifier_neuve()

    def test_restauration_en_ligne_refusee_avant_lecture(self):
        nom, contenu = self.instance_neuve()
        adresse, envoi = reverse("installation_restauration"), {"fichier": SimpleUploadedFile(nom, contenu), "phrase": self.PHRASE}
        with patch("socle.sauvegarde.restaurer_instance_neuve") as restaurer:
            with patch("django.http.request.HttpRequest._load_post_and_files", side_effect=AssertionError("corps lu")):
                self.assertRedirects(self.client.post(adresse, envoi), reverse("installation"), fetch_redirect_response=False)  # sans jeton
            for limite in (patch("socle.vues_installation.RESTAURATION_MAX", -1), patch("socle.vues_installation.shutil.disk_usage", return_value=mock.Mock(free=10))):
                self.client.post(reverse("installation_jeton"), {"jeton": settings.JETON_INSTALLATION})
                with limite, patch("django.http.request.HttpRequest._load_post_and_files", side_effect=AssertionError("corps lu")):
                    self.assertContains(self.client.post(adresse, envoi), "Fichier refusé", status_code=413)
            strict = Client(enforce_csrf_checks=True)
            strict.cookies = self.client.cookies  # jeton d'installation déjà donné, mais pas de jeton CSRF
            self.assertEqual(strict.post(adresse, envoi).status_code, 403)
        restaurer.assert_not_called()

    def test_restauration_en_ligne_compte_cree_entre_temps(self):
        """La vérification finale est dans la transaction qui remplace la base."""
        nom, contenu = self.instance_neuve()
        with patch.object(sauvegarde, "_verifier_version", side_effect=lambda travail: Utilisateur.objects.create(email="autre@exemple.org")):
            self.assertEqual(self.envoyer_en_ligne(nom, contenu).status_code, 404)
        self.assertEqual(Utilisateur.objects.get().email, "autre@exemple.org")
        self.assertEqual(list(self.medias.iterdir()), [])

    def test_restauration_en_ligne_version_plus_recente(self):
        MigrationRecorder(connection).record_applied("socle", "9999_futur")
        self.addCleanup(lambda: MigrationRecorder(connection).record_unapplied("socle", "9999_futur"))
        self.assertContains(self.envoyer_en_ligne(*self.instance_neuve()), "version plus récente")
        self.verifier_neuve()

    def test_restauration_en_ligne_echouee_redevient_neuve(self):
        nom, contenu = self.instance_neuve()
        achever = "socle.management.commands.restore.achever"
        with patch(achever, side_effect=ValueError("donnée privée")), self.assertLogs("socle.sauvegarde", "ERROR") as journal:
            self.assertContains(self.envoyer_en_ligne(nom, contenu), "redevenue neuve")
        self.assertNotIn("donnée privée", str(journal.output))
        self.verifier_neuve()
        self.assertTrue(Instance.objects.exists())

        # Même le retour en arrière échoue : plus aucune page, jusqu'à la reprise par la commande.
        with patch(achever, side_effect=ValueError("panne")), patch.object(sauvegarde, "_revenir_a_neuf", side_effect=OSError("panne")), self.assertLogs("socle.sauvegarde", "ERROR"):
            self.assertRedirects(self.envoyer_en_ligne(nom, contenu), reverse("installation"), fetch_redirect_response=False)
        for page in ("accueil", "connexion", "installation"):
            self.assertContains(self.client.get(reverse(page)), "manage.py restore", status_code=503)
        [archive] = sauvegarde.archives_gardees()
        self.restaurer(str(archive))
        self.assertEqual(self.client.get(reverse("connexion")).status_code, 200)
        self.assertEqual(Utilisateur.objects.get().email, "chef@exemple.org")

    def test_demarrage_oublie_une_sauvegarde_coupee(self):
        ReglageSauvegarde.objects.update(en_cours_depuis=timezone.now())
        call_command("backup", "--startup")
        self.assertIsNone(ReglageSauvegarde.charger().en_cours_depuis)
        self.assertEqual(sauvegarde.lister(self.local), [])

    def test_restaurer_depuis_l_emplacement_choisi(self):
        nom = sauvegarde.nouvelle_phrase(self.PHRASE)
        self.ajouter_webdav()
        distant = sauvegarde.Local()
        distant.dossier = self.medias.parent / "distant"
        distant.dossier.mkdir()
        (distant.dossier / nom).write_bytes((self.dossier / nom).read_bytes())
        (self.dossier / nom).write_bytes((self.dossier / nom).read_bytes()[:-1])
        with patch.object(sauvegarde, "destination", side_effect=lambda e: sauvegarde.Local() if e.mode == "local" else distant):
            sortie = StringIO()
            call_command("restore", stdout=sortie)
            self.assertEqual(sortie.getvalue().strip(), f"{nom}  (local, webdav)")
            with self.assertRaisesMessage(CommandError, f"python manage.py restore {nom} --destination webdav"):
                self.restaurer(nom)
            with self.assertRaisesMessage(CommandError, "Choisissez parmi : local, webdav"):
                self.restaurer(nom, "--destination", "nextcloud")
            self.assertIn("prise dans : WebDAV", self.restaurer(nom, "--destination", "webdav"))

    def test_restaurer_sans_terminal(self):
        with patch("socle.management.commands.restore.sys.stdin", StringIO("")), self.assertRaisesMessage(CommandError, "sans l'option -T"):
            call_command("restore", "lmp-20260101-000000.sauvegarde")

    def test_restaurer_une_sauvegarde_de_la_version_precedente(self):
        """Ancien schéma (0.1.0-beta.2, sans emplacements) dans une base à jour, puis sur un serveur neuf depuis un fichier."""
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes()))
        sel = os.urandom(16)
        cle, fichier = sauvegarde.deriver(self.PHRASE, sel), self.dossier / "lmp-20260101-000000.sauvegarde"
        (self.medias / "a.pdf").write_text("sauvegardé")
        avant = [("socle", "0049_libelles_copies")]
        MigrationExecutor(connection).migrate(avant)
        ancien = MigrationExecutor(connection).loader.project_state(avant).apps.get_model("socle", "ReglageSauvegarde")
        ancien.objects.update_or_create(pk=1, defaults={"destination": "local", "conservation_jours": 7, "sel": sel.hex(), "cle": chiffrer(cle.hex()), "en_cours_depuis": timezone.now()})
        with tempfile.TemporaryDirectory() as travail:
            sauvegarde._ecrire(fichier, Path(travail), cle, sel)
        copie = self.medias.parent / fichier.name  # l'original sera purgé : plus vieux que sa conservation
        copie.write_bytes(fichier.read_bytes())
        MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

        def verifier():
            self.assertEqual(list(EmplacementSauvegarde.objects.values_list("mode", "conservation_jours")), [("local", 7)])
            self.assertIsNone(ReglageSauvegarde.objects.get().en_cours_depuis)
            self.assertTrue(EmplacementSauvegarde.objects.get().acces_partage)
            self.assertEqual((self.medias / "a.pdf").read_text(), "sauvegardé")
            with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, "suspendus"):  # ancien schéma compris
                sauvegarde.sauvegarder()
            sauvegarde.reprendre_envois()
            sauvegarde.sauvegarder()  # la clé reprise sert encore

        EmplacementSauvegarde.objects.update(conservation_jours=90)
        self.ajouter_webdav()
        with patch("urllib.request.OpenerDirector.open", side_effect=ConnectionResetError(104, "reset")):
            self.restaurer(fichier.name)
        verifier()

        with connection.cursor() as curseur:
            curseur.execute("DROP SCHEMA public CASCADE")
            curseur.execute("CREATE SCHEMA public")
        (self.medias / "a.pdf").unlink()
        self.restaurer(str(copie))
        verifier()

    def test_webdav(self):
        with self.assertRaises(sauvegarde.ErreurSauvegarde):
            sauvegarde.WebDAV("http://nuage.exemple.org/d", "u", "m")
        self.local.delete()
        webdav = self.ajouter_webdav()
        self.assertNotIn("secret", webdav.mot_de_passe)
        distant, demandes = {}, []

        def ouvrir(demande, timeout):
            demandes.append(demande)
            nom = demande.full_url.rsplit("/", 1)[-1]
            if demande.method == "PUT":
                self.assertEqual(demande.get_header("Content-type"), "application/octet-stream")
                distant[nom] = demande.data.read()
            elif demande.method == "MOVE":
                distant[demande.get_header("Destination").rsplit("/", 1)[-1]] = distant.pop(nom)
            elif demande.method == "DELETE":
                del distant[nom]
            elif demande.method == "PROPFIND":
                liens = "".join(f"<d:response><d:href>/dav/d/{n}</d:href></d:response>" for n in ["", *distant])
                return BytesIO(f'<d:multistatus xmlns:d="DAV:">{liens}</d:multistatus>'.encode())
            return BytesIO(distant.get(nom, b""))

        with patch("urllib.request.OpenerDirector.open", side_effect=ouvrir):
            sauvegarde.verifier_destination(webdav)
            self.assertEqual(distant, {})
            nom = sauvegarde.nouvelle_phrase(self.PHRASE)
            self.assertEqual(list(distant), [nom])
            self.assertEqual(sauvegarde.lister(webdav), [nom])
        self.assertTrue(distant[nom].startswith(sauvegarde.MAGIE))
        self.assertTrue(all(d.get_header("Authorization").startswith("Basic ") for d in demandes))


class EmplacementsMigrationTests(TransactionTestCase):
    def test_la_destination_devient_un_emplacement(self):
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes()))
        quand, secret = timezone.now(), chiffrer("secret-distant")
        distant = {"url": "https://nuage.exemple.org/remote.php/dav/files/u/", "identifiant": "u", "mot_de_passe": secret}
        commun = {"conservation_jours": 7, "reussie_le": quand, "echec_le": quand, "echec": "disque plein"}
        vide = {"url": "", "identifiant": "", "mot_de_passe": ""}
        for mode, attendu in (("webdav", distant), ("local", vide), ("", None)):
            with self.subTest(mode):
                avant = [("socle", "0051_instance_fuseau")]
                MigrationExecutor(connection).migrate(avant)
                ancien = MigrationExecutor(connection).loader.project_state(avant).apps.get_model("socle", "ReglageSauvegarde")
                ancien.objects.update_or_create(pk=1, defaults={"destination": mode, "frequence_jours": 3, "sel": "ab", "cle": "c", **commun, **distant})
                MigrationExecutor(connection).migrate([("socle", "0052_emplacements_sauvegarde")])
                reglage = ReglageSauvegarde.objects.get()
                self.assertEqual((reglage.frequence_jours, reglage.sel, reglage.cle), (3, "ab", "c"))
                emplacements = list(EmplacementSauvegarde.objects.values("mode", *commun, *distant))
                self.assertEqual(emplacements, [{"mode": mode, **commun, **attendu}] if mode else [])


class BaseSauvegarde(Base):
    def setUp(self):
        super().setUp()
        temporaire = tempfile.TemporaryDirectory()
        self.addCleanup(temporaire.cleanup)
        reglages_temporaires = override_settings(DOSSIER_SAUVEGARDES=temporaire.name)
        reglages_temporaires.enable()
        self.addCleanup(reglages_temporaires.disable)
        self.dossier = Path(temporaire.name)
        self.admin = self.compte("chef@exemple.org")
        Utilisateur.objects.filter(pk=self.admin.pk).update(is_superuser=True, double_auth_depuis=timezone.now())
        self.admin.refresh_from_db()

    def poster(self, etape, *args, **champs):
        return self.client.post(reverse(f"reglages_sauvegardes_{etape}", args=args), {"mot_de_passe": MDP, "conservation_jours": 30} | champs)


class EcransSauvegardeTests(BaseSauvegarde):
    PHRASE = "une phrase assez longue"

    def test_documentation_en_lien_dans_un_nouvel_onglet(self):
        self.entrer(self.admin)
        lien = f'<a href="https://docs.liturgicalmusicplanner.org/{settings.VERSION}/installation/sauvegardes.html" target="_blank" rel="noopener noreferrer">'
        self.assertContains(self.client.get(reverse("reglages_sauvegardes_ajouter")), lien, count=2)  # Dropbox et Google
        for mode, n in (("dropbox", 1), ("google", 1), ("local", 0)):
            self.assertContains(self.client.get(reverse("reglages_sauvegardes_destination", args=[mode])), lien, count=n)
        self.poster("destination", "local")
        for nom in ("reglages_sauvegardes_phrase", "reglages_sauvegardes"):
            self.assertContains(self.client.get(reverse(nom)), lien)

    def test_reserve_aux_administrateurs(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        for nom, *args in ([""], ["_ajouter"], ["_destination", "local"], ["_retirer", "local"], ["_frequence"], ["_phrase"], ["_reprendre"]):
            self.assertEqual(self.client.get(reverse(f"reglages_sauvegardes{nom}", args=args)).status_code, 403)
        with mock.patch.object(sauvegarde, "lancer") as lancer:
            self.assertEqual(self.client.post(reverse("reglages_sauvegardes_maintenant")).status_code, 403)
        lancer.assert_not_called()
        self.assertNotContains(self.client.get(reverse("reglages_general")), "Les sauvegardes ne sont pas")

    def test_parcours(self):
        self.entrer(self.admin)
        self.assertContains(self.client.get(reverse("reglages_general")), "Les sauvegardes ne sont pas")
        self.assertRedirects(self.client.get(reverse("reglages_sauvegardes_phrase")), reverse("reglages_sauvegardes_ajouter"))
        choix = self.client.get(reverse("reglages_sauvegardes_ajouter"))
        for mode in ("local", "nextcloud", "webdav", "kdrive", "pcloud", "s3", "dropbox", "google"):
            self.assertContains(choix, reverse("reglages_sauvegardes_destination", args=[mode]))
        self.assertEqual(self.client.get(reverse("reglages_sauvegardes_destination", args=["inconnu"])).status_code, 404)
        page = self.client.get(reverse("reglages_sauvegardes_destination", args=["local"]))
        self.assertEqual(list(page.context["form"].fields), ["conservation_jours", "mot_de_passe"])  # rien des autres modes
        self.assertContains(page, "Étape 2 sur 3")
        self.assertContains(self.poster("destination", "local", mot_de_passe="faux"), "Mot de passe incorrect.")
        with mock.patch.object(sauvegarde, "verifier_destination", side_effect=sauvegarde.ErreurSauvegarde("refus")):
            self.assertContains(self.poster("destination", "local"), "rien n&#x27;a été enregistré : refus")
        self.assertFalse(EmplacementSauvegarde.objects.exists())
        self.assertRedirects(self.poster("destination", "local", conservation_jours=0), reverse("reglages_sauvegardes_phrase"))
        self.assertEqual(EmplacementSauvegarde.objects.get().conservation_jours, 0)
        self.assertEqual(list(self.dossier.iterdir()), [])
        self.assertContains(self.client.get(reverse("reglages_sauvegardes")), "Définir la phrase secrète")
        self.assertRedirects(self.poster("frequence", frequence_jours=2), reverse("reglages_sauvegardes"))
        self.assertEqual(ReglageSauvegarde.objects.get().frequence_jours, 2)
        self.assertContains(self.client.get(reverse("reglages_sauvegardes_phrase")), "n'est pas conservée")
        with mock.patch.object(sauvegarde, "lancer") as lancer:
            self.poster("phrase", phrase=self.PHRASE)  # sans la case
            lancer.assert_not_called()
            fin = self.poster("phrase", phrase=self.PHRASE, notee="on")
        self.assertRedirects(fin, reverse("reglages_sauvegardes"))
        lancer.assert_called_once_with("--new-passphrase", phrase=self.PHRASE)
        self.assertNotIn(self.PHRASE, str(list(Journal.objects.values())) + str(list(ReglageSauvegarde.objects.values())))

    def test_commande_de_restauration_affichee(self):
        self.entrer(self.admin)
        EmplacementSauvegarde.objects.create(mode="local")
        nom = "lmp-20260101-000000.sauvegarde"
        (self.dossier / nom).touch()
        self.assertContains(
            self.client.get(reverse("reglages_sauvegardes")),
            f"<code>docker compose run --rm app python manage.py restore {nom} --destination local</code>", html=True,
        )
        self.assertIn(" restore 'a b; c' --destination ", sauvegarde.commande_restauration("a b; c", "local"))

    def test_phrase_generee_et_regeneration(self):
        self.entrer(self.admin)
        ReglageSauvegarde.objects.update_or_create(pk=1, defaults={"cle": "x"})
        EmplacementSauvegarde.objects.create(mode="local")
        page = self.client.get(reverse("reglages_sauvegardes_phrase"))
        self.assertContains(page, "seront effacées et inutilisables")
        self.assertContains(page, "elle vaut pour toutes vos sauvegardes")
        self.assertContains(page, 'data-copier="#phrase"')
        self.assertIn("no-store", page["Cache-Control"])
        self.assertRegex(self.phrase_affichee(page), r"^(\w{5}-){4}\w{5}$")
        with mock.patch.object(sauvegarde, "lancer") as lancer:
            self.poster("phrase", phrase=self.PHRASE, notee="on")
            lancer.assert_not_called()  # sans l'accord d'effacement
            self.poster("phrase", phrase=self.PHRASE, notee="on", effacer="on")
        lancer.assert_called_once()

    def phrase_affichee(self, page):
        """La phrase lue à l'écran ; le champ envoyé doit porter la même."""
        lue = re.search(r'<p id="phrase"><code>([^<]+)</code>', page.content.decode())[1]
        self.assertRegex(page.content.decode(), f'<input type="hidden" name="phrase" value="{re.escape(lue)}"')
        return lue

    def test_la_phrase_affichee_est_celle_installee(self):
        self.entrer(self.admin)
        EmplacementSauvegarde.objects.create(mode="local")
        url = reverse("reglages_sauvegardes_phrase")
        phrase = self.phrase_affichee(self.client.get(url))
        self.assertNotEqual(phrase, self.phrase_affichee(self.client.get(url)))
        with mock.patch.object(sauvegarde, "lancer") as lancer:
            # Réaffichée après une erreur, la page garde la phrase déjà notée.
            self.assertEqual(self.phrase_affichee(self.poster("phrase", phrase=phrase)), phrase)
            self.assertEqual(self.phrase_affichee(self.poster("phrase", phrase=phrase, notee="on", mot_de_passe="faux")), phrase)
            with mock.patch.object(sauvegarde, "en_cours", return_value=True):
                self.assertEqual(self.phrase_affichee(self.poster("phrase", phrase=phrase, notee="on")), phrase)
            self.assertNotIn(phrase, str(dict(self.client.session)))
            for refusee in ("", "x" * (sauvegarde.PHRASE_MIN - 1)):
                self.assertRedirects(self.poster("phrase", phrase=refusee, notee="on"), url)
            lancer.assert_not_called()
            self.poster("phrase", phrase=phrase, notee="on")
        lancer.assert_called_once_with("--new-passphrase", phrase=phrase)

    def test_la_phrase_passe_par_l_entree_standard(self):
        with mock.patch.object(sauvegarde.subprocess, "Popen") as popen:
            sauvegarde.lancer("--new-passphrase", phrase=self.PHRASE)
        self.assertNotIn(self.PHRASE, str(popen.call_args))
        popen.return_value.stdin.write.assert_called_once_with(self.PHRASE.encode())
        entree = mock.Mock(buffer=BytesIO(self.PHRASE.encode()))
        with mock.patch("sys.stdin", entree), mock.patch.object(sauvegarde, "nouvelle_phrase", return_value="nom") as nouvelle:
            call_command("backup", "--new-passphrase", stdout=StringIO())
        nouvelle.assert_called_once_with(self.PHRASE)

    def test_destination_webdav_et_etat(self):
        self.entrer(self.admin)
        champs = {"url": "https://nuage.exemple.org/d", "identifiant": "a", "mot_de_passe_destination": "secret-distant"}
        with mock.patch.object(sauvegarde, "verifier_destination", side_effect=sauvegarde.ErreurSauvegarde("refus")):
            self.assertContains(self.poster("destination", "webdav", **champs), "refus")
        with mock.patch.object(sauvegarde, "verifier_destination"), mock.patch.object(sauvegarde, "occupe", return_value=False), mock.patch.object(sauvegarde, "marquer"):
            self.poster("destination", "webdav", **champs)
            # Autre adresse : le mot de passe enregistré n'y est pas envoyé.
            autre = champs | {"url": "https://ailleurs.exemple.org/", "mot_de_passe_destination": ""}
            self.assertContains(self.poster("destination", "webdav", **autre), "a changé : saisissez aussi le mot de passe")
            EmplacementSauvegarde.objects.update(reussie_le=timezone.now(), a_vider=True, conservation_jours=9)
            self.poster("destination", "webdav", **champs | {"mot_de_passe_destination": ""})
            webdav = EmplacementSauvegarde.objects.get()
            self.assertEqual((webdav.url, dechiffrer(webdav.mot_de_passe), webdav.a_vider), (champs["url"], "secret-distant", True))
            # Même dossier, autre identifiant : l'échec est oublié, pas l'ordre de vider.
            EmplacementSauvegarde.objects.update(echec_le=timezone.now(), echec="refus")
            self.poster("destination", "webdav", **champs | {"identifiant": "b"})
            webdav.refresh_from_db()
            self.assertEqual((webdav.identifiant, webdav.a_vider, webdav.reussie_le is None, webdav.echec_le, webdav.echec), ("b", True, False, None, ""))
            # Nouveau dossier : ni l'état de l'ancien, ni l'ordre de le vider.
            self.poster("destination", "webdav", **champs | {"url": "https://ailleurs.exemple.org/"})
            webdav.refresh_from_db()
            self.assertEqual((webdav.reussie_le, webdav.a_vider, webdav.conservation_jours), (None, False, 30))
            self.poster("destination", "local")  # s'ajoute, sans remplacer
        self.assertEqual([e.mode for e in EmplacementSauvegarde.objects.all()], ["local", "webdav"])
        self.assertNotIn("secret-distant", str(list(Journal.objects.values())))
        (self.dossier / "lmp-20260101-000000.sauvegarde").write_bytes(b"x")
        ReglageSauvegarde.objects.update(cle="x")
        EmplacementSauvegarde.objects.filter(mode="local").update(echec_le=timezone.now(), echec="disque plein")
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=ConnectionResetError(104, "reset")):
            page = self.client.get(reverse("reglages_sauvegardes"))
        self.assertContains(page, "injoignable")
        self.assertContains(page, "lmp-20260101-000000.sauvegarde")
        self.assertContains(page, "disque plein")
        self.assertContains(page, reverse("reglages_sauvegardes_ajouter"))
        nextcloud = EmplacementSauvegarde.objects.create(mode="nextcloud")  # tous les modes sont pris
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=ConnectionResetError(104, "reset")):
            self.assertNotContains(self.client.get(reverse("reglages_sauvegardes_ajouter"), follow=True), reverse("reglages_sauvegardes_ajouter"))
        nextcloud.delete()
        with mock.patch.object(sauvegarde, "lancer") as lancer:
            self.client.post(reverse("reglages_sauvegardes_maintenant"))
        lancer.assert_called_once_with()
        # Retirer : un seul, avec confirmation, sans toucher à ses fichiers.
        self.assertNotContains(self.client.get(reverse("reglages_sauvegardes_retirer", args=["local"])), "le seul emplacement")
        self.assertContains(self.poster("retirer", "local", mot_de_passe="faux"), "Mot de passe incorrect.")
        self.assertEqual(EmplacementSauvegarde.objects.count(), 2)
        self.poster("retirer", "local")
        self.assertEqual(EmplacementSauvegarde.objects.get().mode, "webdav")
        self.assertTrue((self.dossier / "lmp-20260101-000000.sauvegarde").exists())
        self.assertContains(self.client.get(reverse("reglages_sauvegardes_retirer", args=["webdav"])), "le seul emplacement")
        with override_settings(DEMO=True):
            self.assertEqual(self.poster("retirer", "webdav").status_code, 403)
        self.assertEqual(self.poster("retirer", "local").status_code, 404)

    def test_envois_suspendus(self):
        self.entrer(self.admin)
        ReglageSauvegarde.objects.update_or_create(pk=1, defaults={"cle": "x"})
        EmplacementSauvegarde.objects.create(mode="local")
        url, reprendre = reverse("reglages_sauvegardes"), reverse("reglages_sauvegardes_reprendre")
        self.assertNotContains(self.client.get(url), reprendre)
        with tempfile.TemporaryDirectory() as medias, override_settings(MEDIA_ROOT=medias), mock.patch.object(sauvegarde, "lancer") as lancer:
            marque = Path(medias, sauvegarde.SUSPENDUS)
            marque.touch()
            page = self.client.get(url)
            self.assertContains(page, "a été restaurée")
            self.assertContains(page, reprendre)
            self.assertNotContains(page, reverse("reglages_sauvegardes_maintenant"))
            self.assertContains(self.client.get(reverse("reglages_verifications")), "a été restaurée")
            self.assertContains(self.client.get(reverse("reglages_general")), "a été restaurée")
            self.assertContains(self.client.post(reverse("reglages_sauvegardes_maintenant"), follow=True), "message error")
            self.assertRedirects(self.poster("phrase", phrase=self.PHRASE, notee="on", effacer="on"), url)
            lancer.assert_not_called()
            with mock.patch.object(sauvegarde, "verifier_destination") as essai:
                self.assertContains(self.client.post(reverse("reglages_verifications_tester"), follow=True), "Emplacements non testés")
            essai.assert_not_called()
            self.client.get(reprendre)
            self.assertContains(self.poster("reprendre", mot_de_passe="faux"), "Mot de passe incorrect.")
            self.assertTrue(marque.exists())
            with sauvegarde.restauration_unique():
                self.assertContains(self.poster("reprendre"), "déjà en cours")
            self.assertRedirects(self.poster("reprendre"), url)
            self.assertFalse(marque.exists())
            self.assertNotContains(self.client.get(url), reprendre)

    def test_alerte_et_avis_d_echec(self):
        reglage = ReglageSauvegarde(cle="x", frequence_jours=1)
        self.assertIn("pas configurées", sauvegarde.alerte(reglage))
        local = EmplacementSauvegarde.objects.create(mode="local", reussie_le=timezone.now())
        self.assertIsNone(sauvegarde.alerte(reglage))
        EmplacementSauvegarde.objects.update(reussie_le=timezone.now() - timedelta(days=5))
        self.assertIn("trop ancienne", sauvegarde.alerte(reglage))
        with avec_mail():
            sauvegarde._noter_echecs({local: "disque plein"})
        self.assertEqual(self.admin.notification_set.count(), 1)
        self.assertEqual([m.to for m in mail.outbox], [[self.admin.email]])
        # Le même jour : un autre emplacement en panne se dit, le même non.
        webdav = EmplacementSauvegarde.objects.create(mode="webdav")
        for attendu in (2, 2):
            sauvegarde._noter_echecs({local: "disque plein", webdav: "refus"})
            self.assertEqual(self.admin.notification_set.count(), attendu)

    def test_emplacements_lus_ensemble_et_jamais_attendus_longtemps(self):
        self.entrer(self.admin)
        ReglageSauvegarde.charger()
        ReglageSauvegarde.objects.update(cle="x")
        for mode in ("local", "webdav", "s3"):
            EmplacementSauvegarde.objects.create(mode=mode)
        ensemble, fin = threading.Barrier(3), threading.Event()

        def lister(emplacement):
            ensemble.wait(5)  # l'un après l'autre, le premier attendrait les autres en vain
            if emplacement.mode == "s3":
                fin.wait(5)
            return [f"lmp-de-{emplacement.mode}"]

        with mock.patch.object(sauvegarde, "lister", lister), mock.patch.object(sauvegarde, "DELAI_LISTE", 1):
            page = self.client.get(reverse("reglages_sauvegardes"))
            fin.set()
        self.assertContains(page, "lmp-de-local")
        self.assertContains(page, "lmp-de-webdav")
        self.assertNotContains(page, "lmp-de-s3")
        self.assertContains(page, "le serveur est injoignable", count=1)

    def test_phrase_malgre_un_emplacement_injoignable(self):
        self.entrer(self.admin)
        EmplacementSauvegarde.objects.create(mode="local")
        webdav = EmplacementSauvegarde(mode="webdav", url="https://nuage.exemple.org/d", identifiant="u")
        webdav.definir_mot_de_passe("secret")
        webdav.save()
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=ConnectionResetError(104, "reset")), mock.patch.object(sauvegarde, "lancer") as lancer:
            page = self.client.get(reverse("reglages_sauvegardes_phrase"))
            self.assertContains(page, "WebDAV est inaccessible")
            self.assertIn("effacer", page.context["form"].fields)
            champs = {"phrase": self.PHRASE, "notee": "on"}
            self.poster("phrase", **champs)
            lancer.assert_not_called()  # sans l'accord d'effacement
            self.poster("phrase", **champs, effacer="on")
            lancer.assert_called_once()
            EmplacementSauvegarde.objects.filter(mode="local").delete()
            self.assertRedirects(self.client.get(reverse("reglages_sauvegardes_phrase")), reverse("reglages_sauvegardes"))


class ServicesWebDAVTests(BaseSauvegarde):
    """kDrive, pCloud et WebDAV : formulaires, création du dossier, dossier déjà occupé."""

    def setUp(self):
        super().setUp()
        self.entrer(self.admin)
        self.demandes, self.dossiers, self.contenu = [], set(), ""
        reseau = mock.patch("urllib.request.OpenerDirector.open", side_effect=self.repondre)
        reseau.start()
        self.addCleanup(reseau.stop)

    def repondre(self, demande, timeout):
        url = demande.full_url
        self.demandes.append((demande.method, url))
        if demande.method == "MKCOL":
            parent = url.rstrip("/").rsplit("/", 1)[0] + "/"
            if url in self.dossiers:
                raise FauxNextcloud.erreur(405)
            if parent.count("/") > 3 and parent not in self.dossiers:
                raise FauxNextcloud.erreur(409)
            self.dossiers.add(url)
        if demande.method == "PROPFIND":
            return BytesIO(f'<d:multistatus xmlns:d="DAV:"><d:href>{self.contenu}</d:href></d:multistatus>'.encode())
        return BytesIO()

    def test_kdrive_et_pcloud(self):
        champs = {"identifiant": "ana@exemple.org", "mot_de_passe_destination": "secret", "dossier": "a/b"}
        self.assertContains(self.poster("destination", "kdrive", numero="12.evil.org/", **champs), "en chiffres")
        self.assertEqual(self.demandes, [])
        self.poster("destination", "kdrive", numero="123", **champs)
        self.poster("destination", "pcloud", region="ewebdav.pcloud.com", **champs)
        self.assertEqual(
            {e.mode: e.url for e in EmplacementSauvegarde.objects.all()},
            {"kdrive": "https://123.connect.kdrive.infomaniak.com/a/b", "pcloud": "https://ewebdav.pcloud.com/a/b"},
        )
        self.assertIn("https://ewebdav.pcloud.com/a/", self.dossiers)
        page = self.client.get(reverse("reglages_sauvegardes_destination", args=["kdrive"]))
        self.assertEqual((page.context["form"]["numero"].value(), page.context["form"]["dossier"].value()), ("123", "a/b"))
        self.assertNotContains(page, "secret")

    def test_webdav_dossier_occupe(self):
        champs = {"url": "https://nuage.exemple.org/d", "identifiant": "u", "mot_de_passe_destination": "secret"}
        self.contenu = "/d/lmp-20260101-000000.sauvegarde"
        page = self.poster("destination", "webdav", **champs)
        self.assertContains(page, "contient déjà des sauvegardes")
        self.assertNotContains(page, "des sauvegardes :")
        self.assertFalse(EmplacementSauvegarde.objects.exists())
        self.poster("destination", "webdav", **champs, partager="on")
        self.assertEqual(self.poster("destination", "webdav", **champs | {"mot_de_passe_destination": ""}).status_code, 302)
        self.assertNotIn("MKCOL", [m for m, _u in self.demandes])


class SignatureS3Tests(SimpleTestCase):
    def test_exemples_officiels(self):
        """Exemples de la documentation AWS, « Signature Calculations for the Authorization Header » (clés d'exemple publiques)."""
        for suite, plus, attendu in (
            ("test.txt", {"range": "bytes=0-9"}, "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"),
            ("?lifecycle=", {}, "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"),
            ("?prefix=J&max-keys=2", {}, "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"),
        ):
            with self.subTest(suite):
                entetes = {"x-amz-date": "20130524T000000Z", "x-amz-content-sha256": hashlib.sha256(b"").hexdigest()} | plus
                signature = s3.signer("GET", f"https://examplebucket.s3.amazonaws.com/{suite}", entetes, "us-east-1", "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
                self.assertTrue(signature.startswith("AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request,"))
                self.assertTrue(signature.endswith(f"Signature={attendu}"), signature)


class FauxS3:
    """Service S3 à la place du réseau : un espace, pages de deux fichiers."""

    CLE, SECRET = "CLEACCES", "secret-s3-tres-long"

    def __init__(self):
        self.fichiers, self.envois, self.demandes, self.pannes = {}, {}, [], {}

    @staticmethod
    def erreur(http, code):
        return urllib.error.HTTPError("https://s3.exemple.org", http, "x", {}, BytesIO(f"<Error><Code>{code}</Code><StringToSign>cite-par-le-service</StringToSign></Error>".encode()))

    @staticmethod
    def reponse(texte="", **entetes):
        corps = BytesIO(texte if isinstance(texte, bytes) else texte.encode())
        corps.headers = entetes
        return corps

    def __call__(self, demande, timeout):
        parties = urlsplit(demande.full_url)
        cle = unquote(parties.path).removeprefix("/espace").removeprefix("/")
        q = dict(parse_qsl(parties.query, keep_blank_values=True))
        geste = f"{demande.method} {' '.join(sorted(q))}".strip()
        self.demandes.append(geste)
        entetes = {n: demande.get_header(n.capitalize()) for n in ("x-amz-date", "x-amz-content-sha256")}
        assert timeout and parties.netloc == "s3.exemple.org" and self.SECRET not in str(demande.header_items())
        assert entetes["x-amz-content-sha256"] == hashlib.sha256(demande.data or b"").hexdigest()
        if demande.get_header("Authorization") != s3.signer(demande.method, demande.full_url, entetes, "gra", self.CLE, self.SECRET):
            raise self.erreur(403, "SignatureDoesNotMatch")
        if geste in self.pannes:
            panne = self.pannes[geste]
            if isinstance(panne, str):
                return self.reponse(panne)
            raise panne
        if "list-type" in q:
            noms = sorted(n for n in self.fichiers if n.startswith(q["prefix"]) and "/" not in n.removeprefix(q["prefix"]))
            debut = int(q.get("continuation-token", "0"))
            suite = f"<IsTruncated>true</IsTruncated><NextContinuationToken>{debut + 2}</NextContinuationToken>" if noms[debut + 2:] else "<IsTruncated>false</IsTruncated>"
            liste = "".join(f"<Contents><Key>{n}</Key></Contents>" for n in noms[debut:debut + 2])
            return self.reponse(f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{liste}{suite}</ListBucketResult>')
        if geste == "GET prefix uploads":  # un reste s'appelle « rang:fichier »
            restes = [(e, e.partition(":")[2]) for e in self.envois]
            liste = "".join(f"<Upload><Key>{n}</Key><UploadId>{e}</UploadId></Upload>" for e, n in restes if n.startswith(q["prefix"]))
            return self.reponse(f'<ListMultipartUploadsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{liste}</ListMultipartUploadsResult>')
        if "uploads" in q:
            self.envois["envoi/1"] = {}
            return self.reponse("<R><UploadId>envoi/1</UploadId></R>")
        if "uploadId" in q:
            morceaux = self.envois[q["uploadId"]]
            if demande.method == "PUT":
                morceaux[int(q["partNumber"])] = demande.data
                return self.reponse(ETag=f'"{q["partNumber"]}"')
            del self.envois[q["uploadId"]]
            if demande.method == "POST":
                recus = re.findall(r'<PartNumber>(\d+)</PartNumber><ETag>"(\d+)"</ETag>', demande.data.decode())
                assert recus == [(str(n), str(n)) for n in sorted(morceaux)]
                self.fichiers[cle] = b"".join(morceaux[n] for n in sorted(morceaux))
                return self.reponse('  <?xml version="1.0"?><CompleteMultipartUploadResult/>')
        elif demande.method == "PUT":
            self.fichiers[cle] = demande.data
        elif demande.method == "DELETE":
            self.fichiers.pop(cle, None)
        elif cle not in self.fichiers:
            raise self.erreur(404, "NoSuchKey")
        else:
            return self.reponse(self.fichiers[cle])
        return self.reponse()


class S3Tests(BaseSauvegarde):
    CHAMPS = {"service": "https://s3.exemple.org/", "region": "GRA", "espace": "espace", "dossier": "équipe a/lmp",
              "identifiant": FauxS3.CLE, "mot_de_passe_destination": FauxS3.SECRET}

    def setUp(self):
        super().setUp()
        self.entrer(self.admin)
        self.service = FauxS3()
        reseau = mock.patch("urllib.request.OpenerDirector.open", side_effect=self.service)
        reseau.start()
        self.addCleanup(reseau.stop)

    def test_formulaire(self):
        for champ, valeur, attendu in (
            ("service", "http://s3.exemple.org", "seulement https"), ("service", "https://s3.exemple.org/espace", "seulement https"),
            ("espace", "a/b", "sans « / »"), ("region", "a/b", "code de la région"), ("identifiant", "a b", "recopiez-la"),
        ):
            with self.subTest(champ=champ, valeur=valeur):
                self.assertContains(self.poster("destination", "s3", **self.CHAMPS | {champ: valeur}), attendu)
        self.assertEqual(self.service.demandes, [])
        page = self.poster("destination", "s3", **self.CHAMPS | {"mot_de_passe_destination": "faux"})
        self.assertContains(page, "SignatureDoesNotMatch")
        self.assertNotContains(page, "cite-par-le-service")
        self.assertFalse(EmplacementSauvegarde.objects.exists())

        self.service.fichiers["équipe a/lmp/lmp-20260101-000000.sauvegarde"] = b"x"
        self.assertContains(self.poster("destination", "s3", **self.CHAMPS), "contient déjà des sauvegardes")
        self.assertEqual(self.poster("destination", "s3", **self.CHAMPS, partager="on").status_code, 302)
        lieu = EmplacementSauvegarde.objects.get()
        self.assertEqual((lieu.url, lieu.region), ("https://s3.exemple.org/espace/%C3%A9quipe%20a/lmp", "gra"))
        self.assertEqual(dechiffrer(lieu.mot_de_passe), FauxS3.SECRET)
        self.assertNotIn(FauxS3.SECRET, str(list(Journal.objects.values())))
        page = self.client.get(reverse("reglages_sauvegardes_destination", args=["s3"]))
        self.assertNotContains(page, FauxS3.SECRET)
        self.assertEqual([page.context["form"][n].value() for n in ("service", "region", "espace", "dossier")], ["https://s3.exemple.org", "gra", "espace", "équipe a/lmp"])
        # La clé secrète enregistrée ne sert pas à une autre adresse.
        sans = self.CHAMPS | {"mot_de_passe_destination": ""}
        self.assertContains(self.poster("destination", "s3", **sans | {"service": "https://ailleurs.exemple.org"}), "saisissez aussi la clé secrète")
        self.assertEqual(self.poster("destination", "s3", **sans, conservation_jours=9).status_code, 302)
        self.assertEqual(EmplacementSauvegarde.objects.get().conservation_jours, 9)

    def lieu(self):
        lieu = EmplacementSauvegarde(mode="s3", url="https://s3.exemple.org/espace/lmp-backup", region="gra", identifiant=FauxS3.CLE)
        lieu.definir_mot_de_passe(FauxS3.SECRET)
        return lieu

    def test_envoyer_lister_recevoir_effacer(self):
        lieu = self.lieu()
        cible = sauvegarde.destination(lieu)
        noms = [f"lmp-2026010{j}-000000.sauvegarde" for j in range(1, 6)]
        self.service.fichiers |= {"lmp-backup/autre/" + noms[0]: b"", "ailleurs/" + noms[0]: b""}
        with mock.patch.object(s3, "MORCEAU", 10):
            for nom, contenu in zip(noms, (b"", b"x" * 10, b"abcdefghij" * 2 + b"k", b"y" * 20, b"z")):
                self.dossier.joinpath("source").write_bytes(contenu)
                cible.envoyer(self.dossier / "source", nom)
                cible.recevoir(nom, self.dossier / "retour")
                self.assertEqual(self.dossier.joinpath("retour").read_bytes(), contenu)
        self.assertEqual((self.service.demandes.count("POST uploads"), self.service.demandes.count("PUT partNumber uploadId")), (2, 5))
        self.assertEqual(sauvegarde.lister(lieu), noms[::-1])  # sur trois pages, sans les autres dossiers
        cible.supprimer(noms[0])
        self.assertEqual(sauvegarde.lister(lieu), noms[:0:-1])

    def test_restes_d_envois_interrompus(self):
        cible, source = sauvegarde.destination(self.lieu()), self.dossier / "source"
        source.write_bytes(b"x" * 25)
        recent = f"lmp-{timezone.localtime():%Y%m%d-%H%M%S}.sauvegarde"
        vieux = "lmp-20260101-000000.sauvegarde"
        gardes = {f"1:lmp-backup/{recent}": {}, f"2:lmp-backup/autre/{vieux}": {}, f"3:{vieux}": {}, "4:lmp-backup/lmp-photo.jpg": {}}
        self.service.envois = gardes | {f"5:lmp-backup/{vieux}": {}, f"6:lmp-backup/{vieux}": {}}
        with mock.patch.object(s3, "MORCEAU", 10):
            cible.envoyer(source, recent)
            self.assertEqual(self.service.envois, gardes)
            self.service.pannes = {"GET prefix uploads": self.service.erreur(403, "AccessDenied")}
            with self.assertLogs("socle.s3", "WARNING") as journal:
                cible.envoyer(source, "autre")  # le ménage refusé n'empêche pas la sauvegarde
        self.assertNotIn("cite-par-le-service", str(journal.output))
        self.assertEqual(set(self.service.fichiers), {f"lmp-backup/{recent}", "lmp-backup/autre"})

    def test_echecs(self):
        cible, source = sauvegarde.destination(self.lieu()), self.dossier / "source"
        source.write_bytes(b"x" * 25)
        for geste, panne, attendu in (
            ("PUT partNumber uploadId", ConnectionResetError(104, "reset"), "injoignable"),
            ("PUT partNumber uploadId", self.service.erreur(403, "AccessDenied"), "droits nécessaires"),
            ("POST uploadId", "<Error><Code>InternalError</Code></Error>", "assembler"),
            ("POST uploadId", "pas du XML", "Lecture ou écriture impossible"),
        ):
            with self.subTest(geste=geste, attendu=attendu), mock.patch.object(s3, "MORCEAU", 10):
                self.service.pannes = {geste: panne}
                with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, attendu), sauvegarde._erreurs():
                    cible.envoyer(source, "x")
                self.assertEqual((self.service.fichiers, self.service.envois, self.service.demandes[-1]), ({}, {}, "DELETE uploadId"))
        for http, code, attendu in (
            (301, "PermanentRedirect", "la région ou l'adresse"), (403, "RequestTimeTooSkewed", "l'heure de ce serveur"),
            (404, "NoSuchBucket", "cet espace n'existe pas"), (500, "InternalError", "HTTP 500"),
        ):
            with self.subTest(code):
                self.service.pannes = {"GET delimiter list-type prefix": self.service.erreur(http, code)}
                with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, attendu) as leve:
                    sauvegarde.lister(self.lieu())
                self.assertNotIn("cite-par-le-service", str(leve.exception))
        with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, "https://"):
            s3.S3("http://s3.exemple.org/espace/d", "gra", "a", "b")


class FauxDropbox:
    """Dropbox à la place du réseau : le dossier d'une application, pages de deux fichiers."""

    CLE, CODE = "cleapp123456", "code-affiche"

    def __init__(self):
        self.fichiers, self.envois, self.demandes, self.pannes = {}, {}, [], {}
        self.jetons, self.revoques, self.empreinte, self.compte = [], [], "", "dbid:AA-1"
        self.portees = "account_info.read files.content.read files.content.write files.metadata.read"

    @staticmethod
    def erreur(http, code):
        return urllib.error.HTTPError("https://api.dropboxapi.com", http, "x", {}, BytesIO(json.dumps({"error_summary": f"{code}/..", "error": "cite-par-le-service"}).encode()))

    @staticmethod
    def refus(code):
        return urllib.error.HTTPError("https://api.dropboxapi.com", 400, "x", {}, BytesIO(json.dumps({"error": code, "error_description": "cite-par-le-service"}).encode()))

    @staticmethod
    def json(**champs):
        return BytesIO(json.dumps(champs).encode())

    def __call__(self, demande, timeout):
        parties = urlsplit(demande.full_url)
        geste = parties.path.removeprefix("/2/").removeprefix("files/")
        self.demandes.append(geste)
        assert timeout and demande.method == "POST" and parties.scheme == "https" and not parties.query
        if geste in self.pannes:
            panne = self.pannes[geste]
            if isinstance(panne, Exception):
                raise panne
            return BytesIO(panne)
        if geste == "/oauth2/token":
            champs = dict(parse_qsl(demande.data.decode()))
            assert parties.netloc == "api.dropboxapi.com" and champs["client_id"] == self.CLE and "client_secret" not in champs and "redirect_uri" not in champs
            if champs["grant_type"] == "refresh_token":
                if champs["refresh_token"] not in self.jetons or champs["refresh_token"] in self.revoques:
                    raise self.refus("invalid_grant")
                return self.json(access_token="acces-" + champs["refresh_token"], expires_in=14400)
            empreinte = base64.urlsafe_b64encode(hashlib.sha256(champs["code_verifier"].encode()).digest()).decode().rstrip("=")
            if (champs["code"], empreinte) != (self.CODE, self.empreinte):
                raise self.refus("invalid_grant")
            self.jetons.append(f"jeton-secret-{len(self.jetons) + 1}")
            return self.json(access_token="inutile", expires_in=14400, refresh_token=self.jetons[-1], account_id=self.compte, scope=self.portees)
        jeton = demande.get_header("Authorization").removeprefix("Bearer acces-")
        if jeton not in self.jetons or jeton in self.revoques:
            raise self.erreur(401, "invalid_access_token")
        if parties.netloc == "api.dropboxapi.com":
            assert demande.get_header("Content-type") == "application/json"
            arguments = json.loads(demande.data)
        else:
            assert (parties.netloc, demande.get_header("Content-type")) == ("content.dropboxapi.com", "application/octet-stream")
            arguments = json.loads(demande.get_header("Dropbox-api-arg").encode("ascii"))
        if geste == "auth/token/revoke":
            assert arguments is None
            self.revoques.append(jeton)
            return BytesIO(b"null")
        if geste.startswith("list_folder"):
            dossier, debut = arguments["cursor"] if "cursor" in arguments else (arguments["path"], 0)
            noms = sorted(c.removeprefix(dossier + "/") for c in self.fichiers if c.startswith(dossier + "/"))
            page = [{".tag": "folder" if "/" in n else "file", "name": n.split("/")[0]} for n in noms[debut:debut + 2]]
            return self.json(entries=page, cursor=[dossier, debut + 2], has_more=bool(noms[debut + 2:]))
        if geste == "upload_session/start":
            self.envois["envoi"] = demande.data
            return self.json(session_id="envoi")
        if geste.startswith("upload_session/"):
            assert arguments["cursor"] == {"session_id": "envoi", "offset": len(self.envois["envoi"])}
            self.envois["envoi"] += demande.data
            if geste == "upload_session/finish":
                assert arguments["commit"]["mode"] == "overwrite"
                self.fichiers[arguments["commit"]["path"]] = self.envois.pop("envoi")
            return self.json()
        if arguments["path"] not in self.fichiers:
            raise self.erreur(409, "path/not_found")
        if geste == "delete_v2":
            del self.fichiers[arguments["path"]]
            return self.json()
        assert geste == "download"
        return BytesIO(self.fichiers[arguments["path"]])


class DropboxTests(BaseSauvegarde):
    def setUp(self):
        super().setUp()
        self.entrer(self.admin)
        self.service = FauxDropbox()
        reseau = mock.patch("urllib.request.OpenerDirector.open", side_effect=self.service)
        reseau.start()
        self.addCleanup(reseau.stop)

    PAGE = "reglages_sauvegardes_connexion"

    def commencer(self, **champs):
        reponse = self.poster("destination", "dropbox", **{"identifiant": FauxDropbox.CLE, "dossier": "équipe a/lmp"} | champs)
        if reponse.status_code == 302 and (demande := self.client.session.get("connexion_sauvegarde")):
            self.service.empreinte = dict(parse_qsl(urlsplit(demande["connexion"]).query))["code_challenge"]
        return reponse

    def valider(self, **champs):
        return self.client.post(reverse(self.PAGE, args=["dropbox"]), champs, follow=True)

    def raccorder(self, **champs):
        self.commencer(**champs)
        return self.valider(code=f" {FauxDropbox.CODE} ")

    def test_parcours(self):
        page = self.client.get(reverse("reglages_sauvegardes_destination", args=["dropbox"]))
        self.assertEqual(list(page.context["form"].fields), ["identifiant", "dossier", "conservation_jours", "partager", "mot_de_passe"])
        self.assertContains(self.commencer(identifiant="a b/c"), "Clé refusée")
        self.assertContains(self.commencer(mot_de_passe="faux"), "Mot de passe incorrect.")
        self.assertRedirects(self.commencer(conservation_jours=12), reverse(self.PAGE, args=["dropbox"]))
        page = self.client.get(reverse(self.PAGE, args=["dropbox"]))
        self.assertContains(page, "https://www.dropbox.com/oauth2/authorize?client_id=cleapp123456&amp;response_type=code&amp;token_access_type=offline&amp;code_challenge=")
        self.assertContains(page, 'name="code"')
        preuve = dechiffrer(self.client.session["connexion_sauvegarde"]["jeton"])
        self.assertRegex(preuve, r"^[A-Za-z0-9_-]{43,128}$")
        self.assertNotIn(preuve, page.content.decode() + str(dict(self.client.session)))
        self.assertContains(self.valider(), "collez le code")
        self.assertEqual(self.service.demandes, [])
        self.assertContains(self.valider(code="faux"), "ce code est refusé ou a expiré")  # la demande reste valable
        fin = self.valider(code=FauxDropbox.CODE)
        self.assertRedirects(fin, reverse("reglages_sauvegardes_phrase"))
        self.assertContains(fin, "essai réussi")
        e = EmplacementSauvegarde.objects.get()
        self.assertEqual((e.mode, e.url, e.identifiant), ("dropbox", "https://www.dropbox.com/cleapp123456/dbid%3AAA-1/%C3%A9quipe%20a/lmp", FauxDropbox.CLE))
        self.assertEqual((e.conservation_jours, dechiffrer(e.mot_de_passe), self.service.revoques, list(self.service.fichiers)), (12, "jeton-secret-1", [], [f"/équipe a/lmp/{sauvegarde.marqueur()}"]))
        self.assertNotIn("jeton-secret", fin.content.decode() + str(list(Journal.objects.values())) + e.mot_de_passe + str(dict(self.client.session)))
        self.assertContains(self.valider(code=FauxDropbox.CODE), "Aucune demande de connexion en cours")

    def test_modifier_puis_remplacer(self):
        self.raccorder()
        EmplacementSauvegarde.objects.update(reussie_le=timezone.now())
        page = self.client.get(reverse("reglages_sauvegardes_destination", args=["dropbox"]))
        self.assertEqual([page.context["form"][n].value() for n in ("identifiant", "dossier")], [FauxDropbox.CLE, "équipe a/lmp"])
        self.assertNotContains(page, "autre compte) :")
        self.commencer(conservation_jours=5)  # même application, même dossier : pas de nouvelle connexion
        e = EmplacementSauvegarde.objects.get()
        self.assertEqual((e.conservation_jours, len(self.service.jetons), e.reussie_le is None), (5, 1, False))
        etat = self.client.get(reverse("reglages_sauvegardes"))
        self.assertContains(etat, "Dossier de l'application Dropbox : équipe a/lmp")
        self.assertNotContains(etat, e.url)
        self.service.fichiers["/autre/lmp-20260101-000000.sauvegarde"] = b"x"
        self.assertContains(self.commencer(dossier="autre"), "contient déjà des sauvegardes")
        self.commencer(dossier="autre", partager="on")
        e.refresh_from_db()
        self.assertEqual((e.url.rsplit("/", 1)[1], e.reussie_le, len(self.service.jetons)), ("autre", None, 1))
        self.assertContains(self.raccorder(dossier="autre", reconnecter="on"), "essai réussi")  # même dossier : rien à confirmer
        e.refresh_from_db()
        self.assertEqual((dechiffrer(e.mot_de_passe), self.service.revoques), ("jeton-secret-2", ["jeton-secret-1"]))
        # Un autre compte : le dossier du même nom n'est pas le même.
        self.service.compte = "dbid:BB-2"
        self.assertContains(self.raccorder(dossier="autre", reconnecter="on"), "contient déjà des sauvegardes")
        self.valider(annuler="1")
        self.assertEqual(self.service.revoques, ["jeton-secret-1", "jeton-secret-3"])
        self.raccorder(dossier="autre", reconnecter="on")
        self.valider(partager="on")
        self.assertEqual(dechiffrer(EmplacementSauvegarde.objects.get().mot_de_passe), "jeton-secret-4")

    def test_refus_au_raccordement(self):
        self.service.portees = "account_info.read files.metadata.read"
        self.assertContains(self.raccorder(), "(files.content.read, files.content.write) : cochez-les")
        self.assertEqual(self.service.revoques, ["jeton-secret-1"])
        self.service.portees = FauxDropbox().portees
        self.service.pannes = {"upload_session/finish": self.service.erreur(409, "path/insufficient_space")}
        page = self.valider(code=FauxDropbox.CODE)
        self.assertContains(page, "plus de place dans Dropbox")
        self.assertNotContains(page, "cite-par-le-service")
        self.assertEqual(self.service.revoques, ["jeton-secret-1", "jeton-secret-2"])
        self.service.pannes = {"upload_session/start": TimeoutError("trop long"), "auth/token/revoke": self.service.erreur(500, "internal")}
        self.assertContains(self.raccorder(), "pas pu être révoqué")
        self.service.pannes = {"/oauth2/token": self.service.refus("invalid_client")}
        self.assertContains(self.raccorder(), "Allow public clients")
        self.assertFalse(EmplacementSauvegarde.objects.exists())
        with mock.patch("socle.vues_sauvegarde.time.time", return_value=time.time() + dropbox.DUREE + 1):
            self.assertContains(self.valider(code=FauxDropbox.CODE), "elle a expiré")

    def test_demande_d_un_autre_service(self):
        self.commencer()
        self.assertContains(self.client.post(reverse(self.PAGE, args=["nextcloud"]), follow=True), "Aucune demande de connexion en cours")
        self.assertEqual(self.service.demandes, [])
        self.assertEqual(self.client.get(reverse(self.PAGE, args=["inconnu"]), follow=True).status_code, 404)

    def test_retirer(self):
        for cas, avis, revoques in (("", False, 1), ("panne", True, 0), ("deja", False, 1), ("suspendu", True, 0)):
            with self.subTest(cas), tempfile.TemporaryDirectory() as medias, override_settings(MEDIA_ROOT=medias):
                self.service.pannes, self.service.revoques = {}, []
                self.raccorder()
                if cas == "panne":
                    self.service.pannes = {"auth/token/revoke": self.service.erreur(503, "x")}
                elif cas == "deja":
                    self.service.revoques = self.service.jetons[-1:]
                elif cas == "suspendu":
                    Path(medias, sauvegarde.SUSPENDUS).touch()
                fin = self.client.post(reverse("reglages_sauvegardes_retirer", args=["dropbox"]), {"mot_de_passe": MDP}, follow=True)
                self.assertFalse(EmplacementSauvegarde.objects.exists())
                self.assertEqual(("Applications connectées" in fin.content.decode(), len(self.service.revoques)), (avis, revoques))

    def test_acces_partage_jamais_revoque(self):
        """Copie restaurée puis « reprise » : l'accès repris est aussi celui de la vraie instance."""
        self.raccorder()
        EmplacementSauvegarde.objects.update(acces_partage=True)
        self.assertContains(self.raccorder(reconnecter="on"), "une autre instance s&#x27;en sert peut-être")
        self.assertEqual((EmplacementSauvegarde.objects.get().acces_partage, self.service.revoques), (False, []))
        EmplacementSauvegarde.objects.update(acces_partage=True)
        fin = self.client.post(reverse("reglages_sauvegardes_retirer", args=["dropbox"]), {"mot_de_passe": MDP}, follow=True)
        self.assertContains(fin, "une autre instance s&#x27;en sert peut-être")
        self.assertEqual(self.service.revoques, [])

    def test_pas_de_changement_pendant_une_sauvegarde(self):
        self.raccorder()
        self.commencer(reconnecter="on")
        ReglageSauvegarde.objects.update_or_create(pk=1, defaults={"en_cours_depuis": timezone.now()})
        for page in (self.commencer(conservation_jours=5), self.valider(code=FauxDropbox.CODE), self.poster("retirer", "dropbox")):
            self.assertContains(page, "Une sauvegarde est en cours, cet emplacement")
        e = EmplacementSauvegarde.objects.get()
        self.assertEqual((e.conservation_jours, len(self.service.jetons)), (30, 1))
        ReglageSauvegarde.objects.update(en_cours_depuis=None)
        self.assertContains(self.valider(code=FauxDropbox.CODE), "essai réussi")  # la demande est restée valable

    def test_marqueur_d_une_autre_installation(self):
        self.service.fichiers["/équipe a/lmp/lmp-instance-autre.txt"] = b"x"
        self.assertContains(self.raccorder(), "une autre installation")
        self.assertFalse(EmplacementSauvegarde.objects.exists())
        # Demande remplacée : l'accès déjà reçu est révoqué.
        self.commencer()
        self.assertEqual(self.service.revoques, ["jeton-secret-1"])
        self.valider(code=FauxDropbox.CODE)
        self.valider(partager="on")
        self.assertIn(f"/équipe a/lmp/{sauvegarde.marqueur()}", self.service.fichiers)
        # Le sien seul ne gêne pas ; aucun n'est purgé.
        del self.service.fichiers["/équipe a/lmp/lmp-instance-autre.txt"]
        e = EmplacementSauvegarde.objects.get()
        self.assertFalse(sauvegarde.occupe(e))
        e.a_vider = True
        sauvegarde._purger(e, "")
        self.assertEqual(list(self.service.fichiers), [f"/équipe a/lmp/{sauvegarde.marqueur()}"])

    def test_envois_suspendus_remplacement(self):
        self.raccorder()
        with tempfile.TemporaryDirectory() as medias, override_settings(MEDIA_ROOT=medias):
            Path(medias, sauvegarde.SUSPENDUS).touch()
            self.assertContains(self.raccorder(reconnecter="on"), "pas été révoqué")
        self.assertEqual((dechiffrer(EmplacementSauvegarde.objects.get().mot_de_passe), self.service.revoques), ("jeton-secret-2", []))

    def lieu(self):
        self.service.jetons = ["jeton"]
        lieu = EmplacementSauvegarde(mode="dropbox", url="https://www.dropbox.com/cle/compte/%C3%A9quipe", identifiant=FauxDropbox.CLE)
        lieu.definir_mot_de_passe("jeton")
        return lieu

    def test_envoyer_lister_recevoir_effacer(self):
        lieu = self.lieu()
        cible = sauvegarde.destination(lieu)
        noms = [f"lmp-2026010{j}-000000.sauvegarde" for j in range(1, 6)]
        self.service.fichiers |= {"/équipe/autre/" + noms[0]: b"", "/ailleurs/" + noms[0]: b""}
        with mock.patch.object(dropbox, "MORCEAU", 10):
            for nom, contenu in zip(noms, (b"", b"x" * 10, b"abcdefghij" * 2 + b"k", b"y" * 20, b"z")):
                self.dossier.joinpath("source").write_bytes(contenu)
                cible.envoyer(self.dossier / "source", nom)
                cible.recevoir(nom, self.dossier / "retour")
                self.assertEqual(self.dossier.joinpath("retour").read_bytes(), contenu)
        self.assertEqual([self.service.demandes.count(g) for g in ("upload_session/append_v2", "/oauth2/token")], [3, 1])
        self.assertEqual(sauvegarde.lister(lieu), noms[::-1])  # sur plusieurs pages, sans les sous-dossiers
        cible.fin = 0  # accès expiré : renouvelé
        cible.supprimer(noms[0])
        self.assertEqual(sauvegarde.lister(lieu), noms[:0:-1])

    def test_echecs(self):
        for geste, panne, attendu in (
            ("list_folder", self.service.erreur(401, "missing_scope"), "Permissions"),
            ("list_folder", self.service.erreur(409, "path/not_found"), "plus dans Dropbox"),
            ("list_folder", self.service.erreur(429, "too_many_requests"), "réessayez plus tard (HTTP 429, too_many_requests)"),
            ("list_folder", urllib.error.HTTPError("u", 302, "x", {}, BytesIO(b"<html>")), "HTTP 302"),
            ("list_folder", b"[]", "incompréhensible"),
            ("list_folder", ConnectionResetError(104, "reset"), "accès à Internet"),
            ("/oauth2/token", self.service.refus("invalid_grant"), "Me connecter de nouveau à Dropbox"),
        ):
            with self.subTest(attendu):
                self.service.pannes = {geste: panne}
                with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, attendu) as leve:
                    sauvegarde.lister(self.lieu())
                self.assertNotIn("cite-par-le-service", str(leve.exception))
        self.service.pannes = {"upload_session/append_v2": ConnectionResetError(104, "reset")}
        self.dossier.joinpath("source").write_bytes(b"x" * 25)
        with mock.patch.object(dropbox, "MORCEAU", 10), self.assertRaises(sauvegarde.ErreurSauvegarde):
            sauvegarde.destination(self.lieu()).envoyer(self.dossier / "source", "x")
        self.assertEqual(self.service.fichiers, {})


class FauxGoogle:
    """Google à la place du réseau : révocation par compte, pages de deux fichiers, morceaux parfois reçus en partie."""

    CLE, SECRET, CODE = "123456-abc.apps.googleusercontent.com", "code-secret-client", "code-de-retour"
    ENVOI = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=1"

    class Reponse(BytesIO):
        def __init__(self, contenu=b"", status=200, **entetes):
            super().__init__(contenu)
            self.status, self.headers = status, entetes

    def __init__(self):
        self.fichiers, self.demandes, self.pannes, self.corps = {}, [], {}, []
        self.jetons, self.revoques, self.empreinte, self.compte = {}, [], "", "1111"
        self.portee, self.adresse, self.garde = google.PORTEE, self.ENVOI, None

    @staticmethod
    def erreur(http, code):
        corps = {"error": {"code": http, "message": "cite-par-le-service", "errors": [{"reason": code, "message": "cite-par-le-service"}]}}
        return urllib.error.HTTPError("https://www.googleapis.com", http, "x", {}, BytesIO(json.dumps(corps).encode()))

    @staticmethod
    def refus(code):
        return urllib.error.HTTPError("https://oauth2.googleapis.com", 400, "x", {}, BytesIO(json.dumps({"error": code, "error_description": "cite-par-le-service"}).encode()))

    def json(self, **champs):
        return self.Reponse(json.dumps(champs).encode())

    def deposer(self, nom, contenu, **plus):
        identifiant = f"id{len(self.demandes)}-{len(self.fichiers)}"
        self.fichiers[identifiant] = {"name": nom, "contenu": contenu, "parents": [], "mimeType": "", "appProperties": {}} | plus
        return identifiant

    def noms(self):
        return [f["name"] for f in self.fichiers.values() if f["mimeType"] != google.DOSSIER]

    def __call__(self, demande, timeout):
        parties = urlsplit(demande.full_url)
        geste = f"{demande.method} {parties.path.removeprefix('/drive/v3/')}"
        self.demandes.append(geste)
        assert timeout and parties.scheme == "https"
        if geste in self.pannes:
            panne = self.pannes[geste]
            if isinstance(panne, Exception):
                raise panne
            return self.Reponse(panne)
        if parties.netloc == "oauth2.googleapis.com":
            assert not parties.query and not demande.get_header("Authorization")
            champs = dict(parse_qsl(demande.data.decode()))
            if geste == "POST /revoke":
                if champs["token"] in self.revoques:
                    raise self.refus("invalid_token")
                self.revoques += [j for j, compte in self.jetons.items() if compte == self.jetons[champs["token"]] and j not in self.revoques]
                return self.Reponse()
            assert geste == "POST /token" and (champs["client_id"], champs["client_secret"]) == (self.CLE, self.SECRET)
            if champs["grant_type"] == "refresh_token":
                if champs["refresh_token"] not in self.jetons or champs["refresh_token"] in self.revoques:
                    raise self.refus("invalid_grant")
                return self.json(access_token="acces-" + champs["refresh_token"], expires_in=3600)
            empreinte = base64.urlsafe_b64encode(hashlib.sha256(champs["code_verifier"].encode()).digest()).decode().rstrip("=")
            if (champs["code"], empreinte, champs["redirect_uri"]) != (self.CODE, self.empreinte, google.adresse_retour()):
                raise self.refus("invalid_grant")
            jeton = f"jeton-secret-{len(self.jetons) + 1}"
            self.jetons[jeton] = self.compte
            return self.json(access_token="inutile", expires_in=3600, refresh_token=jeton, scope=self.portee)
        assert parties.netloc == "www.googleapis.com"
        jeton = demande.get_header("Authorization").removeprefix("Bearer acces-")
        if jeton not in self.jetons or jeton in self.revoques:
            raise self.erreur(401, "authError")
        parametres = dict(parse_qsl(parties.query))
        if geste == "GET about":
            return self.json(user={"permissionId": self.jetons[jeton]})
        if geste == "GET files":
            assert parametres["q"].endswith(" and trashed = false")
            if marque := re.search("value='([0-9a-f]{64})'", parametres["q"]):
                trouves = [i for i, f in self.fichiers.items() if f["appProperties"] == {"lmp": marque[1]}]
            else:
                parent = re.match("'([^']+)' in parents", parametres["q"])[1]
                trouves = [i for i, f in self.fichiers.items() if parent in f["parents"] and f["mimeType"] != google.DOSSIER]
            debut = int(parametres.get("pageToken", 0))
            suite = {"nextPageToken": str(debut + 2)} if trouves[debut + 2:] else {}
            return self.json(files=[{"id": i, "name": self.fichiers[i]["name"]} for i in trouves[debut:debut + 2]], **suite)
        if geste == "POST files":
            return self.json(id=self.deposer(contenu=b"", nom="", **json.loads(demande.data)))
        if geste == "POST /upload/drive/v3/files":
            self.envoi, self.corps = json.loads(demande.data), b""
            return self.Reponse(Location=self.adresse)
        if geste == "PUT /upload/drive/v3/files":
            plage, taille = demande.get_header("Content-range").removeprefix("bytes ").split("/")
            if plage != "*":
                debut, fin = map(int, plage.split("-"))
                assert debut == len(self.corps) and fin - debut + 1 == len(demande.data)
                self.corps += demande.data[:self.garde]
            if len(self.corps) == int(taille):
                return self.json(id=self.deposer(self.envoi["name"], self.corps, parents=self.envoi["parents"]))
            raise urllib.error.HTTPError(demande.full_url, 308, "x", {"Range": f"bytes=0-{len(self.corps) - 1}"} if self.corps else {}, BytesIO())
        identifiant = geste.rsplit("/", 1)[1]
        if demande.method == "DELETE":
            del self.fichiers[identifiant]
            return self.Reponse(status=204)
        assert parametres == {"alt": "media"}
        return self.Reponse(self.fichiers[identifiant]["contenu"])


class GoogleTests(BaseSauvegarde):
    def setUp(self):
        super().setUp()
        self.entrer(self.admin)
        self.service = FauxGoogle()
        reseau = mock.patch("urllib.request.OpenerDirector.open", side_effect=self.service)
        reseau.start()
        self.addCleanup(reseau.stop)

    CONNEXION = "/settings/backups/destination/google/connect/"

    def commencer(self, **champs):
        return self.poster("destination", "google", **{"identifiant": FauxGoogle.CLE, "secret": FauxGoogle.SECRET, "dossier": "équipe a/lmp"} | champs)

    def demande(self):
        """Ce que Google reçoit quand l'administrateur clique."""
        return dict(parse_qsl(urlsplit(self.client.session["connexion_sauvegarde"]["connexion"]).query))

    def revenir(self, **champs):
        demande = self.demande()
        self.service.empreinte = demande["code_challenge"]
        return self.client.get(reverse("reglages_sauvegardes_google"), {"state": demande["state"], "code": FauxGoogle.CODE} | champs, follow=True)

    def raccorder(self, **champs):
        self.commencer(**champs)
        return self.revenir()

    def secrets(self):
        return json.loads(dechiffrer(EmplacementSauvegarde.objects.get().mot_de_passe))

    def test_parcours(self):
        self.assertEqual(settings.SESSION_COOKIE_SAMESITE, "Lax")  # « Strict » ferait perdre la session au retour de Google
        page = self.client.get(reverse("reglages_sauvegardes_destination", args=["google"]))
        self.assertEqual(list(page.context["form"].fields), ["identifiant", "secret", "dossier", "conservation_jours", "partager", "mot_de_passe"])
        self.assertContains(page, f"<code>{settings.URL_PUBLIQUE}/settings/backups/google/return/</code>")
        self.assertContains(self.commencer(identifiant="abc"), "ID client refusé")
        self.assertContains(self.commencer(mot_de_passe="faux"), "Mot de passe incorrect.")
        self.assertRedirects(self.commencer(conservation_jours=12), self.CONNEXION)
        demande = self.demande()
        self.assertEqual({n: demande[n] for n in ("client_id", "redirect_uri", "response_type", "scope", "access_type", "prompt", "code_challenge_method")}, {
            "client_id": FauxGoogle.CLE, "redirect_uri": google.adresse_retour(), "response_type": "code", "scope": "https://www.googleapis.com/auth/drive.file",
            "access_type": "offline", "prompt": "consent", "code_challenge_method": "S256",
        })
        page = self.client.get(self.CONNEXION)
        self.assertContains(page, "Se connecter avec Google")
        self.assertNotIn(FauxGoogle.SECRET, page.content.decode() + str(dict(self.client.session)))
        self.client.post(self.CONNEXION, {"code": FauxGoogle.CODE})  # rien ne s'échange sans le state
        self.assertEqual(self.service.demandes, [])
        fin = self.revenir()
        self.assertRedirects(fin, reverse("reglages_sauvegardes_phrase"))
        self.assertContains(fin, "essai réussi")
        e = EmplacementSauvegarde.objects.get()
        self.assertEqual((e.mode, e.url, e.identifiant, e.conservation_jours), ("google", "https://drive.google.com/123456/1111/%C3%A9quipe%20a/lmp", FauxGoogle.CLE, 12))
        self.assertEqual((self.secrets(), self.service.revoques, self.service.noms()), ([FauxGoogle.SECRET, "jeton-secret-1"], [], [sauvegarde.marqueur()]))
        visible = fin.content.decode() + str(list(Journal.objects.values())) + e.mot_de_passe + str(dict(self.client.session))
        self.assertNotIn("jeton-secret", visible)
        self.assertNotIn(FauxGoogle.SECRET, visible)
        self.assertContains(self.client.get(reverse("reglages_sauvegardes_google"), {"state": demande["state"], "code": FauxGoogle.CODE}, follow=True), "Aucune demande de connexion en cours")

    def test_retour_refuse(self):
        self.commencer()
        premier = self.demande()["state"]
        for etat in ("", "faux", "é"):
            self.assertContains(self.revenir(state=etat), "ne correspond pas à la demande en cours")
        self.assertEqual((self.demande()["state"], self.service.demandes), (premier, []))
        self.assertContains(self.revenir(error="access_denied", code=""), "pas donné l'accès")
        self.assertNotEqual(self.demande()["state"], premier)
        self.assertContains(self.revenir(state=premier), "ne correspond pas à la demande en cours")  # ne sert qu'une fois
        self.assertContains(self.revenir(code="faux"), "a expiré : cliquez de nouveau")
        self.assertEqual(self.service.demandes, ["POST /token"])
        autre = Client()
        self.assertIn(reverse("connexion"), autre.get(reverse("reglages_sauvegardes_google"), {"state": self.demande()["state"], "code": "x"}).headers["Location"])
        autre.force_login(self.compte("ana@exemple.org", "modifier_instance"))
        self.assertEqual(autre.get(reverse("reglages_sauvegardes_google")).status_code, 403)
        with mock.patch("socle.vues_sauvegarde.time.time", return_value=time.time() + google.DUREE + 1):
            self.assertContains(self.revenir(), "elle a expiré")
        self.commencer()
        self.assertContains(self.revenir(), "essai réussi")

    def test_adresse_publique_sans_https(self):
        with override_settings(URL_PUBLIQUE="http://musique.exemple.org"):
            self.assertContains(self.commencer(), "Google exige une adresse en https")

    def test_echec_au_raccordement(self):
        self.service.portee = "openid"
        self.assertContains(self.raccorder(), "n&#x27;a pas été accordé")
        self.assertEqual(self.service.revoques, ["jeton-secret-1"])
        self.service.portee = google.PORTEE
        self.service.pannes = {"GET about": self.service.erreur(403, "accessNotConfigured")}
        page = self.revenir()  # sans tout ressaisir
        self.assertContains(page, "cliquez sur « Enable »")
        self.assertNotContains(page, "cite-par-le-service")
        self.service.pannes = {"PUT /upload/drive/v3/files": self.service.erreur(403, "storageQuotaExceeded"), "POST /revoke": self.service.erreur(500, "x")}
        page = self.revenir()
        self.assertContains(page, "plus de place dans Google Drive")
        self.assertContains(page, "myaccount.google.com/connections")
        self.assertEqual((self.service.revoques, EmplacementSauvegarde.objects.exists()), (["jeton-secret-1", "jeton-secret-2"], False))

    def test_modifier_puis_remplacer(self):
        self.raccorder()
        EmplacementSauvegarde.objects.update(reussie_le=timezone.now())
        page = self.client.get(reverse("reglages_sauvegardes_destination", args=["google"]))
        self.assertNotContains(page, FauxGoogle.SECRET)
        self.assertNotContains(page, "autre compte) :")
        self.commencer(secret="", conservation_jours=5)  # pas de nouvelle connexion
        e = EmplacementSauvegarde.objects.get()
        self.assertEqual((e.conservation_jours, len(self.service.jetons), e.reussie_le is None), (5, 1, False))
        etat = self.client.get(reverse("reglages_sauvegardes"))
        self.assertContains(etat, "Dossier dans Google Drive : équipe a/lmp")
        self.assertNotContains(etat, e.url)
        self.assertContains(self.commencer(secret="", identifiant="9-z.apps.googleusercontent.com"), "Saisissez le code secret")
        # Même compte : ni l'échec ni la réussite ne révoquent, Google couperait aussi l'accès enregistré.
        self.service.pannes = {"PUT /upload/drive/v3/files": self.service.erreur(500, "backendError")}
        self.assertContains(self.raccorder(secret="", reconnecter="on"), "réessayez plus tard")
        self.service.pannes = {}
        self.assertEqual((self.service.revoques, self.secrets()[1]), ([], "jeton-secret-1"))
        self.assertContains(self.raccorder(secret="", reconnecter="on"), "essai réussi")
        self.assertEqual((self.service.revoques, self.secrets()), ([], [FauxGoogle.SECRET, "jeton-secret-3"]))
        # Autre compte, dossier déjà utilisé : à confirmer ; abandonné, seul ce compte est révoqué.
        parent = next(i for i, f in self.service.fichiers.items() if f["name"] == "lmp")
        self.service.deposer("lmp-20260101-000000.sauvegarde", b"x", parents=[parent])
        self.service.compte = "2222"
        self.assertContains(self.raccorder(reconnecter="on"), "contient déjà des sauvegardes")
        self.client.post(self.CONNEXION, {"annuler": "1"})
        self.assertEqual((self.service.revoques, self.secrets()[1]), (["jeton-secret-4"], "jeton-secret-3"))
        self.raccorder(reconnecter="on")
        self.client.post(self.CONNEXION, {"partager": "on"})
        self.assertEqual((self.secrets()[1], self.service.revoques), ("jeton-secret-5", ["jeton-secret-4", "jeton-secret-1", "jeton-secret-2", "jeton-secret-3"]))

    def test_retirer(self):
        for cas, avis, revoques in (("", False, 1), ("panne", True, 0), ("deja", False, 1), ("suspendu", True, 0)):
            with self.subTest(cas), tempfile.TemporaryDirectory() as medias, override_settings(MEDIA_ROOT=medias):
                self.service.pannes, self.service.revoques, self.service.jetons = {}, [], {}
                self.raccorder()
                if cas == "panne":
                    self.service.pannes = {"POST /revoke": self.service.erreur(503, "x")}
                elif cas == "deja":
                    self.service.revoques = list(self.service.jetons)
                elif cas == "suspendu":
                    Path(medias, sauvegarde.SUSPENDUS).touch()
                fin = self.client.post(reverse("reglages_sauvegardes_retirer", args=["google"]), {"mot_de_passe": MDP}, follow=True)
                self.assertFalse(EmplacementSauvegarde.objects.exists())
                self.assertEqual(("myaccount.google.com" in fin.content.decode(), len(self.service.revoques)), (avis, revoques))

    def test_acces_partage_meme_projet(self):
        self.raccorder()
        EmplacementSauvegarde.objects.update(acces_partage=True)
        self.raccorder(reconnecter="on")  # même projet, même compte : révoquer couperait encore l'autre instance
        self.assertTrue(EmplacementSauvegarde.objects.get().acces_partage)
        self.service.compte = "2222"
        self.raccorder(reconnecter="on")
        self.assertFalse(EmplacementSauvegarde.objects.get().acces_partage)
        self.assertEqual(self.service.revoques, [])

    def test_envois_suspendus(self):
        """Une copie d'essai partage le projet Google de la vraie instance : même un raccordement raté ne révoque rien."""
        with tempfile.TemporaryDirectory() as medias, override_settings(MEDIA_ROOT=medias):
            Path(medias, sauvegarde.SUSPENDUS).touch()
            self.service.pannes = {"PUT /upload/drive/v3/files": self.service.erreur(500, "x")}
            self.assertContains(self.raccorder(), "pas été révoqué")
            self.service.pannes = {}
            self.raccorder()
            self.assertContains(self.raccorder(reconnecter="on"), "pas été révoqué")
        self.assertEqual(self.service.revoques, [])

    def lieu(self, dossier="%C3%A9quipe"):
        self.service.jetons = {"jeton": "1111"}
        lieu = EmplacementSauvegarde(mode="google", url=f"https://drive.google.com/123456/1111/{dossier}", identifiant=FauxGoogle.CLE)
        lieu.definir_mot_de_passe(json.dumps([FauxGoogle.SECRET, "jeton"]))
        return lieu

    def test_envoyer_lister_recevoir_effacer(self):
        lieu, source, retour = self.lieu(), self.dossier / "source", self.dossier / "retour"
        self.assertEqual(sauvegarde.lister(lieu), [])
        self.assertEqual(self.service.fichiers, {})  # lire ne crée pas le dossier
        noms = [f"lmp-2026010{j}-000000.sauvegarde" for j in range(1, 6)]
        source.write_bytes(b"ailleurs")
        sauvegarde.destination(self.lieu("autre")).envoyer(source, noms[0])
        cible = sauvegarde.destination(lieu)
        with mock.patch.object(google, "MORCEAU", 10):
            for nom, contenu, garde in zip(noms, (b"", b"x" * 10, b"abcdefghij" * 2 + b"k", b"y" * 20, b"0123456789abc"), (None, None, None, None, 7)):
                self.service.garde = garde  # Google ne garde parfois que le début d'un morceau
                source.write_bytes(contenu)
                cible.envoyer(source, nom)
                cible.recevoir(nom, retour)
                self.assertEqual(retour.read_bytes(), contenu)
        self.assertEqual(sauvegarde.lister(lieu), noms[::-1])  # sur plusieurs pages
        cible.fin = 0  # accès expiré : renouvelé
        cible.supprimer(noms[0])
        self.assertEqual(sauvegarde.lister(lieu), noms[:0:-1])
        self.assertEqual(sauvegarde.lister(self.lieu("autre")), [noms[0]])
        with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, "plus dans Google Drive"):
            cible.recevoir(noms[0], retour)
        self.assertEqual([f["name"] for f in self.service.fichiers.values() if f["mimeType"]], ["autre", "équipe"])

    def test_echecs(self):
        for geste, panne, attendu in (
            ("GET files", self.service.erreur(401, "authError"), "Me connecter de nouveau à Google"),
            ("GET files", self.service.erreur(403, "domainPolicy"), "l'administrateur Google"),
            ("GET files", self.service.erreur(429, "rateLimitExceeded"), "réessayez plus tard (HTTP 429, rateLimitExceeded)"),
            ("GET files", urllib.error.HTTPError("u", 302, "x", {}, BytesIO(b"<html>")), "HTTP 302"),
            ("GET files", b"[]", "incompréhensible"),
            ("GET files", ConnectionResetError(104, "reset"), "accès à Internet"),
            ("POST /token", self.service.refus("invalid_grant"), "In production"),
            ("POST /token", self.service.refus("invalid_client"), "saisissez de nouveau l'ID client"),
        ):
            with self.subTest(attendu):
                self.service.pannes = {geste: panne}
                with self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, attendu) as leve:
                    sauvegarde.lister(self.lieu())
                self.assertNotIn("cite-par-le-service", str(leve.exception))
        self.service.pannes = {}
        source = self.dossier / "source"
        source.write_bytes(b"x" * 25)
        for champ, valeur, attendu in (("garde", 0, "interrompu l'envoi"), ("adresse", "https://exemple.org/upload", "incompréhensible"), ("adresse", "http://www.googleapis.com/upload", "incompréhensible")):
            with self.subTest(valeur), mock.patch.object(self.service, champ, valeur), self.assertRaisesMessage(sauvegarde.ErreurSauvegarde, attendu):
                sauvegarde.destination(self.lieu()).envoyer(source, "x")
        self.assertEqual(self.service.noms(), [])


class FauxNextcloud:
    """Nextcloud sous un sous-dossier, à la place du réseau. Le nom de connexion y diffère de l'identifiant du compte."""

    ADRESSE = "https://exemple.org/nuage"
    JETON = "jeton-tres-secret"

    def __init__(self):
        self.autorise, self.acces, self.revoques, self.demandes, self.pannes = False, [], [], [], {}
        self.contenu = ""  # sauvegarde déjà dans le dossier
        self.annonce = {"login": self.ADRESSE + "/login/v2/flow/abc", "endpoint": self.ADRESSE + "/login/v2/poll", "server": self.ADRESSE}

    def __call__(self, demande, timeout):
        chemin = demande.full_url.removeprefix("https://exemple.org")
        self.demandes.append((demande.method, demande.full_url))
        assert timeout and self.JETON not in demande.full_url
        for debut, panne in self.pannes.items():
            if f"{demande.method} {chemin}".startswith(debut):
                raise panne
        if chemin == "/nuage/index.php/login/v2":
            return self.json({"poll": {"token": self.JETON, "endpoint": self.annonce["endpoint"]}, "login": self.annonce["login"]})
        if chemin == "/nuage/login/v2/poll":
            assert demande.data == b"token=" + self.JETON.encode()
            if not self.autorise:
                raise self.erreur(404)
            self.autorise = False
            self.acces.append(f"acces-secret-{len(self.acces) + 1}")
            return self.json({"server": self.annonce["server"], "loginName": "ana@exemple.org", "appPassword": self.acces[-1]})
        nom, secret = base64.b64decode(demande.get_header("Authorization").removeprefix("Basic ")).decode().split(":")
        if nom != "ana@exemple.org" or secret not in self.acces or secret in self.revoques:
            raise self.erreur(401)
        if chemin == "/nuage/ocs/v1.php/cloud/user?format=json":
            return self.json({"ocs": {"data": {"id": "ana b"}}})
        if chemin == "/nuage/ocs/v2.php/core/apppassword" and demande.method == "DELETE":
            self.revoques.append(secret)
            return BytesIO(b"{}")
        assert chemin.startswith("/nuage/remote.php/dav/files/ana%20b/"), chemin
        if demande.method == "PROPFIND":
            return BytesIO(f'<d:multistatus xmlns:d="DAV:"><d:href>{self.contenu}</d:href></d:multistatus>'.encode())
        return BytesIO()

    @staticmethod
    def json(donnees):
        return BytesIO(json.dumps(donnees).encode())

    @staticmethod
    def erreur(code):
        return urllib.error.HTTPError("u", code, "x", {}, None)


class NextcloudTests(BaseSauvegarde):
    def setUp(self):
        super().setUp()
        self.entrer(self.admin)
        self.nuage = FauxNextcloud()
        reseau = mock.patch("urllib.request.OpenerDirector.open", side_effect=self.nuage)
        reseau.start()
        self.addCleanup(reseau.stop)

    def commencer(self, **champs):
        return self.poster("destination", "nextcloud", **{"url": self.nuage.ADRESSE + "/", "dossier": "lmp-backup"} | champs)

    def verifier(self):
        return self.client.post(reverse("reglages_sauvegardes_connexion", args=["nextcloud"]), follow=True)

    def raccorder(self, **champs):
        self.commencer(**champs)
        self.nuage.autorise = True
        return self.verifier()

    def test_dossier_au_choix(self):
        self.assertContains(self.client.get(reverse("reglages_sauvegardes_destination", args=["nextcloud"])), 'value="lmp-backup"')
        for refuse in ("a/../b", "a//b", "..", "a:b", "x\\y"):
            with self.subTest(refuse):
                self.assertContains(self.commencer(dossier=refuse), "Nom de dossier refusé")
        self.assertEqual(self.nuage.demandes, [])
        self.raccorder(dossier="/Musique liturgique/copies/")
        e = EmplacementSauvegarde.objects.get()
        self.assertTrue(e.url.endswith("/files/ana%20b/Musique%20liturgique/copies"))
        self.assertEqual(nextcloud.separer(e.url)[1], "Musique liturgique/copies")
        # Changer de dossier sans se reconnecter ; occupé, il faut cocher la case.
        self.nuage.contenu = "/x/lmp-20260101-000000.sauvegarde"
        page = self.commencer(dossier="autre")
        self.assertContains(page, "contient déjà des sauvegardes")
        self.assertContains(page, 'type="checkbox" name="partager"')
        self.assertEqual(EmplacementSauvegarde.objects.get().url, e.url)
        self.commencer(dossier="autre", partager="on")
        self.assertTrue(EmplacementSauvegarde.objects.get().url.endswith("/ana%20b/autre"))
        self.assertEqual(len(self.nuage.acces), 1)

    def test_dossier_occupe_a_la_connexion(self):
        self.nuage.contenu = "/x/lmp-20260101-000000.sauvegarde"
        self.assertContains(self.raccorder(), "contient déjà des sauvegardes")
        self.assertFalse(EmplacementSauvegarde.objects.exists())
        self.client.post(reverse("reglages_sauvegardes_connexion", args=["nextcloud"]), {"annuler": "1"})
        self.assertEqual(self.nuage.revoques, ["acces-secret-1"])
        self.raccorder()
        self.client.post(reverse("reglages_sauvegardes_connexion", args=["nextcloud"]), {"partager": "on"})
        self.assertEqual(dechiffrer(EmplacementSauvegarde.objects.get().mot_de_passe), "acces-secret-2")
        # Le même dossier, à la reconnexion : rien à confirmer.
        self.assertContains(self.raccorder(reconnecter="on"), "essai réussi")

    def test_parcours_complet(self):
        page = self.client.get(reverse("reglages_sauvegardes_destination", args=["nextcloud"]))
        self.assertEqual(list(page.context["form"].fields), ["url", "dossier", "conservation_jours", "partager", "mot_de_passe"])
        self.assertContains(self.commencer(mot_de_passe="faux"), "Mot de passe incorrect.")
        self.assertEqual(self.nuage.demandes, [])
        self.assertRedirects(self.commencer(conservation_jours=12), reverse("reglages_sauvegardes_connexion", args=["nextcloud"]))
        page = self.client.get(reverse("reglages_sauvegardes_connexion", args=["nextcloud"]))
        self.assertContains(page, f'href="{self.nuage.annonce["login"]}"')
        self.assertNotContains(page, FauxNextcloud.JETON)
        self.assertNotIn(FauxNextcloud.JETON, str(dict(self.client.session)))
        self.assertContains(self.verifier(), "pas encore reçu votre autorisation")
        self.assertFalse(EmplacementSauvegarde.objects.exists())
        self.nuage.autorise = True
        fin = self.verifier()
        self.assertRedirects(fin, reverse("reglages_sauvegardes_phrase"))
        self.assertContains(fin, "essai réussi")
        e = EmplacementSauvegarde.objects.get()
        self.assertTrue(e.url.endswith("/remote.php/dav/files/ana%20b/lmp-backup"))
        self.assertEqual((e.mode, e.identifiant, e.conservation_jours, dechiffrer(e.mot_de_passe)), ("nextcloud", "ana@exemple.org", 12, "acces-secret-1"))
        self.assertEqual([m for m, u in self.nuage.demandes if "/dav/" in u][:4], ["MKCOL", "PUT", "MOVE", "DELETE"])
        self.assertEqual(self.nuage.revoques, [])
        self.assertNotIn("acces-secret", fin.content.decode() + str(list(Journal.objects.values())) + e.mot_de_passe + str(dict(self.client.session)))
        self.assertContains(self.verifier(), "Aucune demande de connexion en cours")

    def test_modifier_puis_remplacer(self):
        self.raccorder()
        EmplacementSauvegarde.objects.update(reussie_le=timezone.now())
        page = self.client.get(reverse("reglages_sauvegardes_destination", args=["nextcloud"]))
        self.assertEqual(page.context["form"]["url"].value(), self.nuage.ADRESSE)
        self.assertNotContains(page, "autre compte) :")
        self.commencer(conservation_jours=5)  # même adresse : pas de nouvelle connexion
        e = EmplacementSauvegarde.objects.get()
        self.assertEqual((e.conservation_jours, len(self.nuage.acces), e.reussie_le is None), (5, 1, False))
        self.raccorder(reconnecter="on")
        e.refresh_from_db()
        self.assertEqual((dechiffrer(e.mot_de_passe), self.nuage.revoques, e.reussie_le is None), ("acces-secret-2", ["acces-secret-1"], False))
        self.nuage.pannes = {"DELETE /nuage/ocs": self.nuage.erreur(503)}
        self.assertContains(self.raccorder(reconnecter="on"), "Ancien accès : ")
        self.assertEqual(dechiffrer(EmplacementSauvegarde.objects.get().mot_de_passe), "acces-secret-3")

    def test_essai_refuse(self):
        self.nuage.pannes = {"PUT ": self.nuage.erreur(507)}
        self.assertContains(self.raccorder(), "rien n&#x27;a été enregistré : il n&#x27;y a plus de place")
        self.assertEqual(self.nuage.revoques, ["acces-secret-1"])
        self.nuage.pannes["DELETE /nuage/ocs"] = TimeoutError("trop long")
        self.assertContains(self.raccorder(), "pas pu être révoqué")
        self.assertFalse(EmplacementSauvegarde.objects.exists())

    def test_autre_serveur_annonce(self):
        for champ in ("login", "endpoint"):
            for url in ("https://ailleurs.exemple.org/x", "http://exemple.org/x", "https://exemple.org:8443/x", "https://a@exemple.org/x", "javascript:x", None):
                with self.subTest(champ=champ, url=url), mock.patch.dict(self.nuage.annonce, {champ: url}):
                    self.assertContains(self.commencer(), "annonce une autre adresse")
        with mock.patch.dict(self.nuage.annonce, {"server": "https://ailleurs.exemple.org"}):
            self.assertContains(self.raccorder(), "annonce une autre adresse")
        self.assertEqual(self.nuage.revoques, ["acces-secret-1"])
        self.assertFalse(any("ailleurs" in u for _m, u in self.nuage.demandes))
        self.assertFalse(EmplacementSauvegarde.objects.exists())

    def test_adresse_refusee(self):
        self.assertContains(self.commencer(url="http://exemple.org/nuage"), "commencer par https")
        self.assertEqual(self.nuage.demandes, [])
        for panne, attendu in ((self.nuage.erreur(302), "renvoie vers une autre"), (self.nuage.erreur(404), "aucun Nextcloud"), (TimeoutError("x"), "injoignable")):
            self.nuage.pannes = {"POST ": panne}
            self.assertContains(self.commencer(), attendu)
        self.assertIsNone(sauvegarde._SansRedirection().redirect_request())
        self.assertEqual(nextcloud.racine("https://exemple.org/nuage/index.php/apps/files?x=1"), "https://exemple.org/nuage")
        with self.assertRaises(sauvegarde.ErreurSauvegarde):
            nextcloud.racine("https://exemple.org:port/")

    def test_verification_en_panne_ou_expiree(self):
        self.commencer()
        self.nuage.pannes = {"POST /nuage/login": self.nuage.erreur(500)}
        self.assertContains(self.verifier(), "Vérification impossible")
        self.nuage.pannes, self.nuage.autorise = {}, True
        with mock.patch("socle.vues_sauvegarde.time.time", return_value=time.time() + nextcloud.DUREE + 1):
            self.assertContains(self.verifier(), "elle a expiré")
        self.assertEqual(self.nuage.acces, [])

    def test_retirer(self):
        for panne, avis, revoques in ((None, False, 1), (503, True, 0), (401, False, 0)):
            with self.subTest(panne=panne):
                self.nuage.pannes, self.nuage.revoques = {}, []
                self.raccorder()
                self.nuage.pannes = {"DELETE /nuage/ocs": self.nuage.erreur(panne)} if panne else {}
                fin = self.client.post(reverse("reglages_sauvegardes_retirer", args=["nextcloud"]), {"mot_de_passe": MDP}, follow=True)
                self.assertFalse(EmplacementSauvegarde.objects.exists())
                self.assertEqual(("pas pu être révoqué" in fin.content.decode(), len(self.nuage.revoques)), (avis, revoques))

    def test_envois_suspendus_acces_non_revoque(self):
        self.raccorder()
        with tempfile.TemporaryDirectory() as medias, override_settings(MEDIA_ROOT=medias):
            Path(medias, sauvegarde.SUSPENDUS).touch()
            self.assertContains(self.raccorder(reconnecter="on"), "pas été révoqué")
            self.assertEqual(dechiffrer(EmplacementSauvegarde.objects.get().mot_de_passe), "acces-secret-2")
            fin = self.client.post(reverse("reglages_sauvegardes_retirer", args=["nextcloud"]), {"mot_de_passe": MDP}, follow=True)
            self.assertContains(fin, "pas été révoqué")
        self.assertFalse(EmplacementSauvegarde.objects.exists())
        self.assertEqual(self.nuage.revoques, [])

    def test_reserve_et_demonstration(self):
        self.commencer()
        self.nuage.demandes.clear()
        with override_settings(DEMO=True):
            self.assertEqual([self.commencer().status_code, self.verifier().status_code], [403, 403])
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        self.assertEqual(self.verifier().status_code, 403)
        self.assertEqual(self.nuage.demandes, [])


class VerificationsTests(Base):
    BON = {
        "SECRET_KEY": "k" * 64, "URL_PUBLIQUE": "https://lmp.exemple.org", "ALLOWED_HOSTS": ["lmp.exemple.org", "testserver"],
        "SECURE_HSTS_SECONDS": 3600, "CSP_BLOQUANTE": True, "PROXYS_DE_CONFIANCE": 1,
    }

    def setUp(self):
        super().setUp()
        self.admin = self.compte("chef@exemple.org")
        Utilisateur.objects.filter(pk=self.admin.pk).update(is_superuser=True, double_auth_depuis=timezone.now())
        self.admin.refresh_from_db()

    def cles(self, **entetes):
        return {r["cle"] for r in self.client.get(reverse("reglages_verifications"), **entetes).context["resultats"]}

    def test_base_sans_superutilisateur(self):
        """Compte créé par compose.yaml : tous les tests, sauvegardes comprises, passent avec ses droits."""
        with connection.cursor() as curseur:
            curseur.execute("SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user")
            self.assertEqual(curseur.fetchone(), (False,))

    def test_premiere_carte_des_administrateurs(self):
        self.entrer(self.admin)
        page = self.client.get(reverse("reglages"))
        self.assertEqual(page.context["cartes"][0][0], "reglages_verifications")

    def test_reserve_aux_administrateurs(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        self.assertEqual(self.client.get(reverse("reglages_verifications")).status_code, 403)
        self.assertEqual(self.client.post(reverse("reglages_verifications_tester")).status_code, 403)
        self.assertEqual(mail.outbox, [])

    def test_controles_declenches(self):
        self.entrer(self.admin)
        with override_settings(DEBUG=True, CSP_BLOQUANTE=False, URL_PUBLIQUE="http://lmp.exemple.org", PROXYS_DE_CONFIANCE=0, MEDIA_ROOT="/nulle/part"):
            cles = self.cles(HTTP_X_FORWARDED_FOR="203.0.113.5")
            self.assertContains(self.client.get(reverse("reglages_verifications")), "compose.override.yaml")  # .env ne suffit pas à activer DEBUG
        self.assertLessEqual({"debug", "http", "hote-different", "proxys", "smtp", "fichiers", "csp", "admin-sans-application", "administrateur-unique", "effacement-donnees"}, cles)
        self.assertNotIn("migrations", cles)
        self.assertNotIn("pg-dump", cles)
        with override_settings(**{c: v for c, v in self.BON.items() if c != "SECRET_KEY"}):
            self.assertIn("proxy-https", self.cles())
        with override_settings(SECRET_KEY="courte"):  # hors client de test : la session serait illisible
            self.assertIn("cle-secrete", [r["cle"] for r in verifications._configuration(None)])

    def test_gravite_effacement_et_pas_d_avis_hsts(self):
        self.assertEqual([r["gravite"] for r in verifications._donnees(None)], [verifications.AVERTISSEMENT])
        request = RequestFactory().get("/", secure=True, HTTP_HOST="lmp.exemple.org")
        with override_settings(**{**self.BON, "SECURE_HSTS_SECONDS": 0}):
            self.assertEqual(list(verifications._adresse(request)), [])

    def test_configuration_correcte(self):
        request = RequestFactory().get("/", secure=True, HTTP_HOST="lmp.exemple.org", HTTP_X_FORWARDED_FOR="203.0.113.5")
        with override_settings(**self.BON), patch.dict(connection.settings_dict, PASSWORD="m" * 16):
            for controle in (verifications._configuration, verifications._adresse, verifications._proxys):
                self.assertEqual(list(controle(request)), [])
        self.entrer(self.admin)
        with patch.object(verifications, "CONTROLES", ()):
            self.assertContains(self.client.get(reverse("reglages_verifications")), "Toutes les vérifications sont passées")

    def test_lien_documentation(self):
        self.entrer(self.admin)
        url = reverse("reglages_verifications")
        self.assertContains(self.client.get(url), f'href="https://docs.liturgicalmusicplanner.org/{settings.VERSION}/verifications/smtp.html"')
        with patch.object(verifications, "DOCUMENTATION", ""):
            self.assertNotContains(self.client.get(url), ">Documentation</a>")

    def test_version_celle_de_compose(self):
        compose = (settings.BASE_DIR / "compose.yaml").read_text()
        self.assertEqual(re.findall(r"/lmp:(\d+\.\d+)\.", compose), [settings.VERSION])

    @avec_mail()
    def test_bouton_de_test(self):
        self.entrer(self.admin)
        EmplacementSauvegarde.objects.create(mode="local")
        url = reverse("reglages_verifications_tester")
        echec = sauvegarde.ErreurSauvegarde("disque plein")
        with patch.object(sauvegarde, "verifier_destination", side_effect=echec):
            reponse = self.client.post(url, follow=True)
        self.assertContains(reponse, "essai envoyé à votre adresse")
        self.assertContains(reponse, "disque plein")
        self.assertEqual(mail.outbox[0].to, [self.admin.email])
        with patch.object(sauvegarde, "verifier_destination"):
            for _ in range(5):
                reponse = self.client.post(url, follow=True)
        self.assertContains(reponse, "Trop d&#x27;essais")
        self.assertEqual(len(mail.outbox), 5)


class ReglageEmailTests(Base):
    ENV = {"SMTP_HOTE": "smtp.exemple.org", "SMTP_PORT": "", "SMTP_UTILISATEUR": "a@exemple.org", "SMTP_MDP": "motdepasse-smtp", "SMTP_EXPEDITEUR": ""}

    def reprendre(self, **env):
        ReglageEmail.objects.all().delete()
        with patch.dict(os.environ, self.ENV | env):
            import_module("socle.migrations.0050_reglage_email").reprendre(apps, None)
        return ReglageEmail.objects.first()

    def test_reprise_complete(self):
        reglage = self.reprendre(SMTP_PORT="2525", SMTP_EXPEDITEUR="Musique <musique@exemple.org>")
        self.assertEqual((reglage.hote, reglage.port, reglage.identifiant), ("smtp.exemple.org", 2525, "a@exemple.org"))
        self.assertEqual(reglage.adresse_expediteur, "Musique <musique@exemple.org>")
        self.assertNotIn("motdepasse-smtp", str(list(ReglageEmail.objects.values())) + repr(reglage))
        self.assertEqual(dechiffrer(reglage.mot_de_passe), "motdepasse-smtp")

    def test_reprise_rien_a_copier(self):
        self.assertIsNone(self.reprendre(SMTP_HOTE=""))
        with override_settings(DEMO=True):
            self.assertIsNone(self.reprendre())

    def test_reprise_port_invalide(self):
        for port in ("abc", "0", "70000"):
            with self.assertLogs("socle.migrations.0050_reglage_email", "WARNING") as logs:
                self.assertEqual(self.reprendre(SMTP_PORT=port).port, 587)
            self.assertNotIn("motdepasse-smtp", str(logs.output))

    def test_parametres_du_backend(self):
        cas = (
            ({}, 587, "a@exemple.org", "motdepasse-smtp", True, False),
            ({"SMTP_PORT": "465"}, 465, "a@exemple.org", "motdepasse-smtp", False, True),
            ({"SMTP_UTILISATEUR": "", "SMTP_MDP": ""}, 587, "", "", False, False),
        )
        for env, *attendu in cas:
            self.reprendre(**env)
            b = mail.get_connection("socle.emails.EmailBackend")
            self.assertEqual([b.port, b.username, b.password, b.use_tls, b.use_ssl], attendu)
            self.assertEqual((b.host, b.timeout), ("smtp.exemple.org", 10))

    def test_sans_serveur_pas_de_repli_sur_localhost(self):
        self.assertEqual(mail.get_connection("socle.emails.EmailBackend").host, "")
        self.assertFalse(ReglageEmail.objects.exists())  # lire n'écrit rien

    def test_expediteur(self):
        for champs, attendu in (
            ({"expediteur": "musique@exemple.org", "identifiant": "a@exemple.org"}, "musique@exemple.org"),
            ({"expediteur": "", "identifiant": "a@exemple.org"}, "a@exemple.org"),
            ({"expediteur": "", "identifiant": ""}, "webmaster@localhost"),
        ):
            ReglageEmail.objects.update_or_create(pk=1, defaults=champs | {"hote": "smtp.exemple.org"})
            envoyer_compte("code", "b@exemple.org", "Sujet", "Texte")
            self.assertEqual(mail.outbox[-1].from_email, attendu)

    def test_mot_de_passe_absent_du_journal(self):
        jeton = demandeur.set(self.compte("ana@exemple.org"))
        self.addCleanup(demandeur.reset, jeton)
        reglage = self.reprendre()
        ancien = reglage.mot_de_passe
        reglage.definir_mot_de_passe("autre-secret")
        reglage.save()
        journal = str(list(Journal.objects.values()))
        self.assertIn("mot de passe", journal)
        for secret in ("autre-secret", ancien, reglage.mot_de_passe):
            self.assertNotIn(secret, journal)

    def test_cle_changee(self):
        self.reprendre()
        def cles():
            return [r["cle"] for r in verifications._courriels(None)]
        self.assertEqual(cles(), [])
        with override_settings(SECRET_KEY="une-autre-cle", SECRET_KEY_FALLBACKS=[]):
            self.assertEqual(cles(), ["smtp-mot-de-passe"])
            self.assertEqual(mail.get_connection("socle.emails.EmailBackend").password, "")

    def test_variables_smtp_encore_dans_le_env(self):
        def cles():
            return [r["cle"] for r in verifications._courriels(None)]
        with patch.dict(os.environ, {"SMTP_MDP": "motdepasse-smtp"}):
            self.assertEqual(cles(), ["smtp"])  # rien n'est encore en base : ne pas faire retirer les variables
            self.reprendre()
            self.assertEqual(cles(), ["smtp-env"])
            with override_settings(DEMO=True):
                self.assertNotIn("smtp-env", cles())
        with patch.dict(os.environ, {"SMTP_MDP": ""}):
            self.assertEqual(cles(), [])



def accepter(**reponses):
    """Remplace `EmailBackend.open` (autospec) : un serveur qui accepte l'expéditeur et le destinataire, sauf réponse contraire."""
    serveur = mock.Mock(**{"mail.return_value": (250, b"ok"), "rcpt.return_value": (250, b"ok")} | reponses)

    def ouvrir(connexion):
        connexion.connection = serveur
    ouvrir.serveur = serveur
    return ouvrir


class PageServeurEmailTests(Base):
    SECRET = "motdepasse-smtp-tres-secret"

    def setUp(self):
        super().setUp()
        self.admin = self.compte("chef@exemple.org")
        Utilisateur.objects.filter(pk=self.admin.pk).update(is_superuser=True, double_auth_depuis=timezone.now())
        self.admin.refresh_from_db()
        self.url = reverse("reglages_serveur_email")

    def poster(self, **champs):
        base = {"hote": "smtp.exemple.org", "port": 587, "identifiant": "a@exemple.org", "expediteur": "", "compte-mot_de_passe": MDP}
        return self.client.post(self.url, base | champs)

    def mot_de_passe(self):
        return dechiffrer(ReglageEmail.objects.get().mot_de_passe)

    def test_reserve_aux_administrateurs(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.poster(mot_de_passe=self.SECRET).status_code, 403)
        self.assertFalse(ReglageEmail.objects.exists())

    def test_mot_de_passe_du_compte_exige(self):
        self.entrer(self.admin)
        with patch.object(smtp.EmailBackend, "open") as ouvrir:
            for action in ("enregistrer", "tester", "envoyer"):
                for saisie, texte in (("faux", "Mot de passe incorrect"), ("", "obligatoire")):
                    self.assertContains(self.poster(action=action, **{"compte-mot_de_passe": saisie}), texte)
        ouvrir.assert_not_called()
        self.assertEqual((ReglageEmail.objects.exists(), mail.outbox), (False, []))

    def test_mot_de_passe_conserve_efface_ou_ressaisi(self):
        self.entrer(self.admin)
        self.assertRedirects(self.poster(mot_de_passe=self.SECRET), self.url)
        self.assertEqual(self.mot_de_passe(), self.SECRET)
        page = self.client.get(self.url)
        for secret in (self.SECRET, ReglageEmail.objects.get().mot_de_passe):
            self.assertNotContains(page, secret)
            self.assertNotIn(secret, str(list(Journal.objects.values())))
        self.assertContains(page, "Effacer le mot de passe")
        self.poster(expediteur="Musique <m@exemple.org>")  # vide : conservé
        self.assertEqual(self.mot_de_passe(), self.SECRET)
        for champs in ({"port": 2525}, {"hote": "smtp.ailleurs.org"}):
            self.assertContains(self.poster(**champs), "ressaisissez le mot de passe")
            self.assertEqual(ReglageEmail.objects.get().hote, "smtp.exemple.org")
        self.poster(hote="smtp.ailleurs.org", mot_de_passe="nouveau-secret")
        self.assertEqual(self.mot_de_passe(), "nouveau-secret")
        self.poster(hote="smtp.ailleurs.org", effacer_mot_de_passe="on")
        self.assertEqual(ReglageEmail.objects.get().mot_de_passe, "")
        self.poster(mot_de_passe=self.SECRET)
        self.assertRedirects(self.poster(hote=""), self.url)  # serveur vidé : plus d'e-mail, ni de mot de passe
        self.assertEqual((ReglageEmail.objects.get().mot_de_passe, mail_configure()), ("", False))

    def test_expediteur(self):
        def valide(texte):
            return ServeurEmailForm({"hote": "smtp.exemple.org", "port": 587, "expediteur": texte}, reglage=ReglageEmail.charger()).is_valid()
        for texte in ("", "m@exemple.org", "Musique <m@exemple.org>", '"Musique, liturgie" <m@exemple.org>'):
            self.assertTrue(valide(texte), texte)
        for texte in ("pas une adresse", "a@exemple.org, b@exemple.org", "Nom <m@exemple.org>\nBcc: x@exemple.org", "Nom\r <m@exemple.org>"):
            self.assertFalse(valide(texte), texte)

    def test_tester_la_connexion(self):
        self.entrer(self.admin)
        accepte = accepter()
        with patch.object(smtp.EmailBackend, "open", autospec=True, side_effect=accepte) as ouvrir, patch.object(smtp.EmailBackend, "close"):
            self.assertContains(self.poster(action="tester", mot_de_passe=self.SECRET), "Connexion réussie.")
            accepte.serveur.rcpt.assert_called_once_with(self.admin.email)
            accepte.serveur.rset.assert_called_once_with()
            for envoi in ("data", "sendmail", "send_message"):
                getattr(accepte.serveur, envoi).assert_not_called()
            connexion = ouvrir.call_args[0][0]
            self.assertEqual((connexion.host, connexion.password, connexion.timeout), ("smtp.exemple.org", self.SECRET, 10))
            self.assertFalse(ReglageEmail.objects.exists())  # essai sans enregistrer
            for erreur, texte in (
                (ConnectionRefusedError(), "Échec : connexion refusée : vérifiez le serveur et le port."), (UnicodeError("idna"), "nom du serveur ou adresse invalide"),
                (socket.gaierror(-2, "Name"), "serveur introuvable"), (TimeoutError(), "ne répond pas"),
            ):
                ouvrir.side_effect = erreur
                reponse = self.poster(action="tester", mot_de_passe=self.SECRET)
                self.assertContains(reponse, texte)
                self.assertContains(reponse, "message error")
                self.assertNotContains(reponse, self.SECRET)
            ouvrir.side_effect = accepte
            self.poster(mot_de_passe=self.SECRET)
            ouvrir.reset_mock()
            self.assertContains(self.poster(action="tester", hote="smtp.ailleurs.org"), "ressaisissez le mot de passe")
            ouvrir.assert_not_called()  # l'ancien mot de passe ne part pas vers un autre serveur
        self.assertIn("Connexion au serveur d", str(list(Journal.objects.values())))
        self.assertNotIn(self.SECRET, str(list(Journal.objects.values())))

    def test_certificat_d_autorite(self):
        def certifier(nom, emetteur=None, cle_emetteur=None):
            cle, sujet, maintenant = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, nom)]), timezone.now()
            signature = cle_emetteur or cle
            certificat = (
                x509.CertificateBuilder().subject_name(sujet).issuer_name(emetteur.subject if emetteur else sujet).public_key(cle.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(maintenant - timedelta(days=1)).not_valid_after(maintenant + timedelta(days=1))
                .add_extension(x509.BasicConstraints(ca=not emetteur, path_length=None), critical=True)
                .add_extension(x509.KeyUsage(emetteur is not None, False, False, False, False, emetteur is None, emetteur is None, False, False), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(cle.public_key()), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signature.public_key()), critical=False)
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(nom)]), critical=False)
                .sign(signature, hashes.SHA256())
            )
            return certificat, cle, certificat.public_bytes(Encoding.PEM).decode(), cle.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()

        autorite, cle_autorite, pem, cle_pem = certifier("autorite.exemple.org")
        _c, _k, feuille, cle_feuille = certifier("smtp.exemple.org", autorite, cle_autorite)
        cote_serveur = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        with tempfile.NamedTemporaryFile("w", suffix=".pem") as fichier:
            fichier.write(feuille + cle_feuille)
            fichier.flush()
            cote_serveur.load_cert_chain(fichier.name)

        def negocier(connexion, nom="smtp.exemple.org"):
            """Poignée de main TLS en mémoire, avec le contexte qui servirait à l'envoi."""
            a, b = ssl.MemoryBIO(), ssl.MemoryBIO()
            client, serveur = connexion.ssl_context.wrap_bio(a, b, server_hostname=nom), cote_serveur.wrap_bio(b, a, server_side=True)
            for bout in (client, serveur, client):
                try:
                    bout.do_handshake()
                except ssl.SSLWantReadError:
                    pass
            accepter()(connexion)

        self.entrer(self.admin)
        with patch.object(smtp.EmailBackend, "open", autospec=True, side_effect=negocier), patch.object(smtp.EmailBackend, "close"):
            self.assertContains(self.poster(action="tester"), "le certificat du serveur est refusé")
            self.assertContains(self.poster(action="tester", autorite=pem), "Connexion réussie.")
            self.assertRedirects(self.poster(autorite=f"Autorité interne\n{pem}"), self.url)
            self.assertEqual(ReglageEmail.objects.get().autorite, pem)
            envoi = mail.get_connection("socle.emails.EmailBackend")  # celui de tous les envois
            negocier(envoi)
            self.assertGreaterEqual(len(envoi.ssl_context.get_ca_certs()), len(ssl.create_default_context().get_ca_certs()) + 1)
            with self.assertRaises(ssl.SSLCertVerificationError):
                negocier(mail.get_connection("socle.emails.EmailBackend"), "autre.exemple.org")
            for port, attendu in ((587, (True, False)), (465, (False, True))):  # chiffré même sans identifiant
                parametres = ReglageEmail(hote="smtp.exemple.org", port=port, autorite=pem).parametres()
                self.assertEqual((parametres["use_tls"], parametres["use_ssl"]), attendu)
            self.assertContains(self.client.get(self.url), pem.splitlines()[1])
            for faux, texte in ((pem + cle_pem, "contient une clé privée"), ("pas un certificat", "Collez un certificat au format PEM"), (pem.replace("MII", "AAA", 1), "Collez un certificat au format PEM"), (pem * 60, "Assurez-vous")):
                self.assertContains(self.poster(autorite=faux), texte)
            self.assertEqual(ReglageEmail.objects.get().autorite, pem)
            self.assertContains(self.poster(action="tester"), "le certificat du serveur est refusé")  # champ vidé : l'essai ne reprend pas l'autorité enregistrée
            self.poster()
        self.assertEqual(ReglageEmail.objects.get().autorite, "")
        self.assertNotIn("BEGIN CERTIFICATE", str(list(Journal.objects.values())))

    def test_tester_sans_accord_du_serveur(self):
        self.entrer(self.admin)
        for effet, genre, texte in (
            (smtplib.SMTPAuthenticationError(535, b"refus"), "warning", "Erreur d&#x27;authentification"),
            (accepter(**{"mail.return_value": (530, b"auth")}), "warning", "Erreur d&#x27;authentification"),  # aucun identifiant saisi
            (accepter(**{"rcpt.return_value": (530, b"auth")}), "warning", "Erreur d&#x27;authentification"),
            (accepter(**{"mail.return_value": (553, b"non")}), "error", "expéditeur refusée"),
            (accepter(**{"rcpt.return_value": (554, b"relay")}), "error", "votre adresse a été refusée"),
        ):
            with self.subTest(texte, genre=genre), patch.object(smtp.EmailBackend, "open", autospec=True, side_effect=effet), patch.object(smtp.EmailBackend, "close") as fermer:
                cache.clear()
                page = self.poster(action="tester", mot_de_passe=self.SECRET)
                self.assertContains(page, texte)
                self.assertContains(page, f"message {genre}")
                self.assertNotContains(page, "Connexion réussie.")
                fermer.assert_called_once_with()
        self.assertEqual(mail.outbox, [])

    def test_erreur_non_reconnue_sans_texte_brut(self):
        self.entrer(self.admin)
        erreur = smtplib.SMTPDataError(554, f"interne.exemple.org {self.SECRET}".encode())
        with patch.object(smtp.EmailBackend, "open", side_effect=erreur), self.assertLogs("socle.vues_email", "WARNING") as logs:
            reponse = self.poster(action="tester", mot_de_passe=self.SECRET)
        self.assertContains(reponse, "erreur inattendue")
        self.assertNotContains(reponse, "interne.exemple.org")
        self.assertIn("interne.exemple.org", str(logs.output))
        self.assertNotIn(self.SECRET, str(logs.output))

    def test_envoyer_un_essai(self):
        self.entrer(self.admin)
        self.assertContains(self.poster(action="envoyer", expediteur="Musique <m@exemple.org>"), "Essai envoyé à votre adresse.")
        self.assertEqual((mail.outbox[0].to, mail.outbox[0].from_email), ([self.admin.email], "Musique <m@exemple.org>"))
        self.assertFalse(ReglageEmail.objects.exists())
        refus = smtplib.SMTPRecipientsRefused({self.admin.email: (550, b"non")})
        with patch("django.core.mail.backends.locmem.EmailBackend.send_messages", side_effect=refus):
            self.assertContains(self.poster(action="envoyer"), "votre adresse a été refusée")

    def test_limite_des_essais(self):
        self.entrer(self.admin)
        with patch.object(smtp.EmailBackend, "open", autospec=True, side_effect=accepter()) as ouvrir, patch.object(smtp.EmailBackend, "close"):
            for _i in range(5):
                self.assertContains(self.poster(action="tester"), "Connexion réussie.")
            self.assertContains(self.poster(action="tester"), "Trop d")
        self.assertEqual(ouvrir.call_count, 5)

    def test_demonstration(self):
        reglage = ReglageEmail(pk=1, hote="smtp.exemple.org", identifiant="a@exemple.org")
        reglage.definir_mot_de_passe(self.SECRET)
        reglage.save()
        self.entrer(self.admin)
        with override_settings(DEMO=True):
            page = self.client.get(self.url)
            self.assertEqual(page.status_code, 200)
            for secret in (self.SECRET, reglage.mot_de_passe):
                self.assertNotContains(page, secret)
            self.assertEqual(self.poster(hote="", action="envoyer").status_code, 403)
        self.assertEqual((ReglageEmail.objects.get().hote, mail.outbox), ("smtp.exemple.org", []))

    def test_lien_depuis_la_vue_d_ensemble(self):
        self.assertEqual([r["lien"] for r in verifications._courriels(None)], [self.url])

class FuseauTests(Base):
    CHAMPS = {"tri_personnes": "nom", "debut_semaine": 0, "ecrire_champ": "to", "langue_unique": "FR", "zone_aelf": "france", "langue": "fr", "double_auth": "personne", "journal_niveau": 20, "journal_debug": 1, "journal_info": 2, "journal_warning": 3, "journal_critical": 0}

    def test_reprise_de_la_variable(self):
        migration = import_module("socle.migrations.0051_instance_fuseau")
        for valeur, attendu in (("America/Toronto", "America/Toronto"), ("", "Europe/Paris")):
            with patch.dict(os.environ, {"FUSEAU": valeur}):
                migration.reprendre(apps, None)
            self.assertEqual(Instance.objects.get().fuseau, attendu)
        with patch.dict(os.environ, {"FUSEAU": "Mars/Olympus"}), self.assertLogs("socle.fuseau", "WARNING"):
            migration.reprendre(apps, None)
        self.assertEqual(Instance.objects.get().fuseau, "Europe/Paris")

    def test_installation_neuve(self):
        Instance.objects.all().delete()
        with patch.dict(os.environ, {"FUSEAU": "America/Toronto"}):
            installer("default")
        self.assertEqual(Instance.objects.get().fuseau, "America/Toronto")

    def test_applique_aux_pages_et_aux_commandes(self):
        Instance.objects.update(fuseau="Pacific/Noumea")
        vus = []

        def noter(*args, **kwargs):
            vus.append(timezone.get_current_timezone_name())

        activer_fuseau(noter)(None)
        with patch("socle.management.commands.erase_data.effacer", side_effect=noter):
            call_command("erase_data", stdout=StringIO())
        self.assertEqual(vus, ["Pacific/Noumea"] * 2)
        self.assertEqual(timezone.get_current_timezone_name(), "Europe/Paris")  # rien ne reste activé

    def test_reglage_par_un_administrateur(self):
        admin = self.compte("chef@exemple.org")
        Utilisateur.objects.filter(pk=admin.pk).update(is_superuser=True, double_auth_depuis=timezone.now())
        url = reverse("reglages_general")
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        self.client.post(url, self.CHAMPS | {"fuseau": "America/Toronto"})
        self.assertEqual(Instance.objects.get().fuseau, "Europe/Paris")
        self.entrer(admin)
        self.assertContains(self.client.post(url, self.CHAMPS | {"fuseau": "Mars/Olympus"}), "Mars/Olympus")
        self.assertEqual(Instance.objects.get().fuseau, "Europe/Paris")
        self.assertRedirects(self.client.post(url, self.CHAMPS | {"fuseau": "America/Toronto"}), url)
        self.assertEqual(Instance.objects.get().fuseau, "America/Toronto")


@installee
class PagesDErreurTests(TestCase):
    def test_aucune_page_par_defaut(self):
        client = self.client_class(enforce_csrf_checks=True)
        cas = (
            (client.post("/login/", {}), 403, "Page expirée"),
            (self.client.get("/login/", headers={"host": "inconnu.example"}), 400, "Demande incorrecte"),
            (self.client.get("/adresse-absente/"), 404, "Page introuvable"),
        )
        for reponse, statut, titre in cas:
            self.assertContains(reponse, titre, status_code=statut)

    def test_reponse_vide_habillee(self):
        from .entetes import pages_d_erreur
        reponse = pages_d_erreur(lambda r: HttpResponse(status=405))(RequestFactory().get("/"))
        self.assertContains(reponse, "Action impossible", status_code=405)
        self.assertEqual(int(reponse["Content-Length"]), len(reponse.content))

    def test_500_sans_contexte(self):
        from django.template.loader import render_to_string
        self.assertIn("Une erreur est survenue", render_to_string("500.html"))


@installee
class IdentiteVisuelleTests(TestCase):
    def test_fichiers_a_la_racine_sans_connexion(self):
        for nom in ("favicon.ico", "favicon.svg", "apple-touch-icon.png", "site.webmanifest", "android-chrome-192x192.png", "android-chrome-512x512.png"):
            self.assertEqual(self.client.get(f"/{nom}").status_code, 200, nom)

    def test_nom_et_logo_par_defaut(self):
        page = self.client.get(reverse("connexion"))
        self.assertEqual(Instance.objects.get().nom, "LMP")
        self.assertContains(page, "#lmp")
        self.assertContains(page, 'rel="manifest" href="/site.webmanifest"')

    def test_liens_markdown_externes_dans_un_nouvel_onglet(self):
        from socle.templatetags.socle import markdown

        self.assertIn('target="_blank" rel="noopener noreferrer"', markdown("[a](https://exemple.org)"))
        self.assertNotIn("target=", markdown("[a](/cookies/)"))

    def test_paroles_en_markdown_sans_lien_ni_bloc(self):
        from socle.templatetags.socle import paroles

        self.assertEqual(paroles("1. **Gras** et *doux*\nsuite\n\n- fin"), "<p>1. <strong>Gras</strong> et <em>doux</em><br>\nsuite</p>\n<p>- fin</p>\n")
        rendu = paroles("# a [b](https://exemple.org) ![c](d.png) <https://exemple.org> <script>")
        self.assertTrue(rendu.startswith("<p># a [b]"))
        for balise in ("<a", "<img", "<h1", "<script"):
            self.assertNotIn(balise, rendu)


class AdressesDestructrices(Base):
    """Toute route qui détruit : une simple visite (lien, image, préchargement) ne change rien, un envoi sans jeton CSRF est refusé."""

    MOTS = re.compile("delete|cancel|clear|erase|remove|forget|revoke|archive|merge|transfer|reset|unpublish|withdraw")

    @staticmethod
    def routes(motifs=None, debut=""):
        for motif in get_resolver().url_patterns if motifs is None else motifs:
            chemin = debut + str(motif.pattern)
            if hasattr(motif, "url_patterns"):
                yield from AdressesDestructrices.routes(motif.url_patterns, chemin)
            elif AdressesDestructrices.MOTS.search(chemin):
                yield chemin, motif

    def etat(self):
        return {
            modele._meta.label: [{k: v for k, v in ligne.items() if k != "last_login"} for ligne in modele._base_manager.order_by("pk").values()]
            for modele in apps.get_models(include_auto_created=True)
            if modele is not Session
        }

    def arguments(self, admin):
        """Un objet réel par route, pour que la visite ait de quoi détruire. Route nouvelle : l'ajouter ici."""
        demain = timezone.now() + timedelta(days=1)
        cible = self.compte("cible@exemple.org")
        lieu = Lieu.objects.create(nom="Église")
        orgue = Orgue.objects.create(nom="Grand orgue", lieu=lieu)
        exterieur = Exterieur.objects.create(nom="De passage", email="passage@exemple.org", peut_reserver_orgue=True)
        jeton = creer(Lien.Nature.EXTERIEUR, demain, exterieur=exterieur)
        reservation = Reservation.objects.create(orgue=orgue, exterieur=exterieur, debut=demain, fin=demain + timedelta(hours=1), refusee=True)
        type_office = TypeOffice.objects.create(nom="Vêpres de test", duree=30)
        office = Office.objects.create(type=type_office, debut=demain, fin=demain + timedelta(hours=1), publie=True)
        Poste.objects.create(office=office, fonction=Fonction.objects.create(nom="Chef de test"), exterieur=exterieur)
        for personne in ({"personne": cible}, {"exterieur": exterieur}):
            Autorisation.objects.create(responsable="R", contact="c", signee_le=timezone.localdate(), **personne)
        for compte in (admin, cible):
            SecondFacteur.objects.create(utilisateur=compte, email=True, secret="x", jeton="j")
        chant = Chant.objects.create(titre="Un chant")
        recueil = Recueil.objects.create(nom="Grand recueil", sigle="GR")
        objets = {
            "reservation": reservation,
            "reservation_annuler": Reservation.objects.create(orgue=orgue, exterieur=exterieur, debut=demain + timedelta(days=1), fin=demain + timedelta(days=1, hours=1)),
            "reservation_effacer": Reservation.objects.create(orgue=orgue, groupe="Chorale", debut=demain + timedelta(days=2), fin=demain + timedelta(days=2, hours=1)),
            "usage": Usage.objects.create(nom="Concert"),
            "orgue": orgue,
            "entretien": Entretien.objects.create(orgue=orgue, date=timezone.localdate(), objet="Accord"),
            "facteur": Facteur.objects.create(nom="Maison Exemple"),
            "signalement": Signalement.objects.create(orgue=orgue, genre="besoin", etat="regle", texte="x"),
            "office": office,
            "programme": Programme.objects.create(office=office, publie=True),
            "programme_retirer": office,  # le `pk` de cette route est celui de l'office
            "programme_retirer_lien": office,
            "autorisation_retirer_compte": cible,
            "autorisation_retirer_exterieur": exterieur,
            "absence": Absence.objects.create(personne=cible, debut=demain, fin=demain + timedelta(days=1)),
            "habitude": Habitude.objects.create(personne=cible, fonction=Fonction.objects.create(nom="Violoniste"), type=type_office, jour=1, heure=datetime(2030, 1, 1, 10).time(), debut=timezone.localdate()),
            "celebration": Celebration.objects.create(nom="Dédicace", rang="solennite", jour=12, mois=10),
            "exterieur": exterieur,
            "type": type_office,
            "groupe": GroupeOffice.objects.create(nom="Heures"),
            "fonction": Fonction.objects.create(nom="Harpiste"),
            "chant": chant,
            "partition": Partition.objects.create(chant=chant, pages=1, fichier="x.pdf", proprietaire=admin, etat="personnelle"),
            "recueil": recueil,
            **dict.fromkeys(("recueil_perso", "recueil_perso_pdf", "recueil_perso_modifier", "recueil_perso_supprimer"), RecueilPersonnalise.objects.create(titre="Vigile")),
            "import": Import.objects.create(nom="repertoire.zip", contenu={"chants": {str(chant.pk): ""}}, fait_le=timezone.now()),
            "reference": Reference.objects.create(recueil=recueil, numero="12", chant=chant),
            "moment": Moment.objects.create(nom="Entrée de test"),
            "temps": Temps.objects.create(nom="Temps de test"),
            "double_auth_retirer": cible,
            "depart_compte": cible,
            "depart_exterieur": exterieur,
            "modele": Group.objects.create(name="Modèle de test"),
            "mediatheque": ImageMediatheque.objects.create(nom="Image", alt="a", fichier="mediatheque/x.png"),
            "lieu": lieu,
            "assistants_application_revoquer": Application.objects.create(name="Essai", redirect_uris="https://exemple.org/", client_type="public", authorization_grant_type="authorization-code"),
        }
        EmplacementSauvegarde.objects.create(mode="local")
        ReglageSauvegarde.charger()  # ligne unique, sinon créée à la première visite
        Instance.objects.update(logo="logo.png", mise_en_page={"pied": "x"})
        admin.accord_donnees_le = timezone.now()
        admin.save()
        fixes = {"jeton": jeton, "uidb64": urlsafe_base64_encode(force_bytes(cible.pk)), "token": default_token_generator.make_token(cible), "mode": "local"}
        return objets, fixes

    def test_visite_sans_effet_et_envoi_sans_jeton_refuse(self):
        admin = self.compte("admin@exemple.org")
        admin.is_superuser = True
        admin.save()
        objets, fixes = self.arguments(admin)
        strict = Client(enforce_csrf_checks=True)
        self.entrer(admin)
        strict.force_login(admin)
        routes = list(self.routes())
        self.client.get(reverse("accueil"))  # écritures de première visite, faites une fois pour toutes
        self.assertGreater(len(routes), 40)
        for chemin, motif in routes:
            with self.subTest(chemin):
                self.assertFalse(getattr(motif.callback, "csrf_exempt", False))
                noms = re.findall(r"<(?:\w+:)?(\w+)>", chemin)
                valeurs = {n: fixes[n] for n in noms if n != "pk"}
                if "pk" in noms:
                    cle = motif.name if motif.name in objets else motif.name.split("_")[0]
                    self.assertIn(cle, objets, "Ajouter un objet pour cette route dans arguments()")
                    valeurs["pk"] = objets[cle].pk
                adresse = reverse(motif.name, kwargs=valeurs)
                avant = self.etat()
                reponse = self.client.get(adresse, {"confirm": "1", "confirmer": "1", "archive": "1", "annule": "1"})
                # par un lien privé qui ne compose pas : 403, rien à détruire
                self.assertIn(reponse.status_code, (200, 302, 405, 403) if "<str:jeton>" in chemin else (200, 302, 405))
                if reponse.status_code == 302:
                    self.assertNotRegex(reponse.url, "^/(login|consent|profile/name)")
                self.assertEqual(self.etat(), avant)
                self.assertEqual(strict.post(adresse, {"confirmer": "1"}).status_code, 403)
                self.assertEqual(self.etat(), avant)


class GabaritsWidgetsTests(SimpleTestCase):
    def test_aucun_script_en_ligne(self):
        """Un widget est rendu sans `request` : pas de nonce, la CSP refuserait son script."""
        noms = [n for f in Path(settings.BASE_DIR).glob("*/forms.py") for n in re.findall(r'template_name = "([^"]+\.html)"', f.read_text())]
        self.assertIn("planning/competences.html", noms)
        for nom in noms:
            source = get_template(nom).template.source
            noms += re.findall(r'{% include "((?!django/)[^"]+)"', source)
            with self.subTest(nom):
                self.assertNotRegex(source, r"(?i)<script|\son[a-z]+\s*=")


class InstallationTests(Base):
    installee = False
    MDP_NEUF = "une-phrase-assez-longue-42"

    def test_precedent_depuis_restaurer_reste_en_restauration(self):
        jeton = reverse("installation_jeton") + "?restore"
        self.client.post(jeton, {"jeton": settings.JETON_INSTALLATION})
        self.assertContains(self.client.get(reverse("installation_restauration")), f'href="{jeton}"')

    def creer(self, jeton=None, **autres):
        """Répond aux écrans jusqu'à la création du compte ; s'arrête au premier refus."""
        donnees = {"jeton": settings.JETON_INSTALLATION if jeton is None else jeton, "email": "admin@exemple.org", "prenom": "Anne", "nom": "Petit",
                   "mot_de_passe1": self.MDP_NEUF, "mot_de_passe2": self.MDP_NEUF, **autres}
        for etape in ("jeton", "identite", "email", "mot_de_passe"):
            reponse = self.client.post(reverse(f"installation_{etape}"), donnees)
            if reponse.status_code != 302:
                break
        return reponse

    def test_toute_page_mene_a_l_assistant_sans_montrer_le_jeton(self):
        for nom in ("accueil", "connexion", "reglages"):
            self.assertRedirects(self.client.get(reverse(nom)), reverse("installation"), fetch_redirect_response=False)
        page = self.client.get(reverse("installation"))
        self.assertContains(page, "Restaurer une sauvegarde")
        self.assertNotContains(page, 'class="barre')  # plein écran, sans le bandeau
        page = self.client.get(reverse("installation_jeton"))
        self.assertContains(page, "Jeton d&#x27;installation")
        self.assertContains(page, "Étape 1 sur 7")
        self.assertNotContains(page, settings.JETON_INSTALLATION)

    def test_sans_jeton_retour_au_premier_ecran(self):
        for etape in ("identite", "email", "mot_de_passe", "restauration"):
            for envoi in (self.client.get, self.client.post):
                self.assertRedirects(envoi(reverse(f"installation_{etape}")), reverse("installation"), fetch_redirect_response=False)
        self.client.post(reverse("installation_jeton"), {"jeton": settings.JETON_INSTALLATION})
        self.assertRedirects(self.client.get(reverse("installation_mot_de_passe")), reverse("installation_identite"))  # rien n'est sauté
        session = self.client.session
        session["installation_preparation"] = {"heure": time.time() - 3601}
        session.save()
        self.assertRedirects(self.client.get(reverse("installation_identite")), reverse("installation"))

    def test_precedent_garde_les_reponses(self):
        self.client.post(reverse("installation_jeton"), {"jeton": settings.JETON_INSTALLATION})
        self.client.post(reverse("installation_identite"), {"prenom": "Anne", "nom": "Petit"})
        self.assertContains(self.client.get(reverse("installation_email")), f'href="{reverse("installation_identite")}"')
        self.assertContains(self.client.get(reverse("installation_identite")), 'value="Anne"')

    def test_mauvais_jeton_aucun_compte(self):
        reponse = self.creer(jeton="faux")
        self.assertContains(reponse, "Jeton incorrect")
        self.assertNotContains(reponse, settings.JETON_INSTALLATION)
        self.assertFalse(Utilisateur.objects.exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_mot_de_passe_soumis_aux_regles(self):
        self.assertContains(self.creer(mot_de_passe1="court", mot_de_passe2="court"), "trop court")
        self.assertFalse(Utilisateur.objects.exists())

    def test_essais_limites(self):
        for _ in range(10):
            self.creer(jeton="faux")
        self.assertContains(self.creer(), "Trop d&#x27;envois")
        self.assertFalse(Utilisateur.objects.exists())

    def test_parcours_complet_puis_fermeture(self):
        session = self.client.session
        session["avant"] = True
        session.save()
        avant = session.session_key
        self.assertRedirects(self.creer(), reverse("installation_organisation"), fetch_redirect_response=False)
        compte = Utilisateur.objects.get()
        self.assertTrue(compte.is_superuser and compte.is_active and compte.check_password(self.MDP_NEUF))
        self.assertEqual(set(compte.groups.values_list("name", flat=True)), {TECHNIQUE, MAITRE})
        self.assertEqual(self.client.session["_auth_user_id"], str(compte.pk))
        self.assertNotEqual(self.client.session.session_key, avant)
        self.assertEqual(self.client.get(reverse("installation")).status_code, 404)
        self.assertEqual(self.creer(email="autre@exemple.org").status_code, 404)
        self.assertNotIn("installation_preparation", self.client.session)
        for etape, saisie, suite in (("organisation", {"nom": "Chœur"}, "langue"), ("langue", {"langue": "fr"}, "fuseau"), ("fuseau", {"fuseau": "America/Toronto"}, "fin")):
            self.assertEqual(self.client.get(reverse(f"installation_{etape}")).status_code, 200)
            self.assertRedirects(self.client.post(reverse(f"installation_{etape}"), saisie), reverse(f"installation_{suite}"), fetch_redirect_response=False)
        self.assertEqual(Instance.objects.values_list("nom", "langue", "fuseau").get(), ("Chœur", "fr", "America/Toronto"))
        fin = self.client.get(reverse("installation_fin"))
        self.assertContains(fin, f'class="carte" href="{reverse("assistant")}"')
        self.assertContains(fin, "Plus tard")
        self.assertContains(self.client.get(reverse("installation_fin")), "Plus tard")  # page rechargée
        for nom in ("organisation", "langue", "fuseau", "jeton", "restauration", "mot_de_passe"):
            self.assertEqual(self.client.get(reverse(f"installation_{nom}")).status_code, 404, nom)
        self.assertEqual(self.client.get(reverse("accueil")).status_code, 200)
        self.assertEqual(Utilisateur.objects.count(), 1)

    def test_etapes_fermees_au_bout_d_une_heure(self):
        self.creer()
        self.assertIn("no-store", self.client.get(reverse("installation_organisation"))["Cache-Control"])
        session = self.client.session
        session["installation"] = [session["installation"][0], time.time() - 3601]
        session.save()
        self.assertEqual(self.client.get(reverse("installation_langue")).status_code, 404)
        self.assertNotIn("installation", self.client.session)

    def test_etapes_reservees_a_l_administrateur_cree(self):
        self.entrer(self.compte("chef@exemple.org"))
        Utilisateur.objects.update(is_superuser=True)
        self.assertEqual(self.client.get(reverse("installation_organisation")).status_code, 404)

    def test_instance_existante_aux_administrateurs_desactives(self):
        Utilisateur.objects.filter(pk=self.compte("chef@exemple.org").pk).update(is_active=False, is_superuser=True)
        self.assertEqual(self.client.get(reverse("installation")).status_code, 404)
        self.assertEqual(self.creer().status_code, 404)
        self.assertRedirects(self.client.get(reverse("accueil")), f"{reverse('connexion')}?next=/", fetch_redirect_response=False)

    def test_creation_simultanee_une_seule_reussit(self):
        self.client.post(reverse("installation_jeton"), {"jeton": settings.JETON_INSTALLATION})
        self.compte("premier@exemple.org")
        with patch("socle.vues_installation.ouvert", return_value=True):  # le second envoi a passé le contrôle avant le premier
            self.assertEqual(self.creer().status_code, 404)
        self.assertEqual(Utilisateur.objects.count(), 1)

    @override_settings(DEMO=True)
    def test_jamais_en_demonstration(self):
        self.assertEqual(self.client.get(reverse("installation")).status_code, 404)
        self.assertEqual(self.client.get(reverse("connexion")).status_code, 200)

    def test_commande_create_admin_ferme_l_assistant(self):
        call_command("create_admin", "chef@exemple.org", "--first-name", "A", "--last-name", "B", stdout=StringIO())
        self.assertEqual(self.client.get(reverse("installation")).status_code, 404)

    def test_jeton_annonce_au_demarrage(self):
        from .vues_installation import annoncer

        with patch("sys.stderr", new_callable=StringIO) as sortie:
            annoncer()
        self.assertIn(settings.JETON_INSTALLATION, sortie.getvalue())
        with override_settings(JETON_DU_ENV=True), patch("sys.stderr", new_callable=StringIO) as sortie:
            annoncer()
        self.assertIn("JETON_INSTALLATION", sortie.getvalue())
        self.assertNotIn(settings.JETON_INSTALLATION, sortie.getvalue())
        self.compte("chef@exemple.org")
        with patch("sys.stderr", new_callable=StringIO) as sortie:
            annoncer()
        self.assertEqual(sortie.getvalue(), "")


class LibellesEtErreursTests(TestCase):
    def test_pas_de_deux_points_apres_une_case(self):
        class Essai(forms.Form):
            case = forms.BooleanField(label="Case")
            texte = forms.CharField(label="Texte")

        rendu = Essai().as_div()
        self.assertIn(">Case</label>", rendu)
        self.assertIn(">Texte\xa0:</label>", rendu)

    def test_les_deux_mots_de_passe_se_distinguent(self):
        self.assertEqual(ServeurEmailForm(reglage=ReglageEmail())["mot_de_passe"].label, "Mot de passe du serveur d'e-mails")
        self.assertEqual(MotDePasseForm(compte=None)["mot_de_passe"].label, "Votre mot de passe de connexion (pour confirmer)")

    def test_erreur_de_sauvegarder_dit_ou_agir(self):
        with self.assertRaisesMessage(CommandError, "Réglages › Sauvegardes"):
            call_command("backup", stdout=StringIO())



@override_settings(GITHUB_COUPE=False)
@patch.object(versions, "ACTUELLE", "0.2.0-alpha.8")
class VersionsTests(Base):
    CHANGELOG = "# Journal\n\n## 0.3.0\n\nTrois <script>x</script>\n\n## 0.2.0\n\nDeux\n\n## 0.1.0-beta.2\n\nAncien\n"

    def github(self, *etiquettes, **autres):
        """Faux GitHub : la liste des versions, puis le journal des changements."""
        liste = json.dumps([{"tag_name": e, "draft": False, "prerelease": True} for e in etiquettes]).encode()
        return patch.object(versions, "ouvrir", **(autres or {"side_effect": [BytesIO(liste), BytesIO(self.CHANGELOG.encode())]}))

    def page(self):
        admin = self.compte("chef@exemple.org")
        Utilisateur.objects.filter(pk=admin.pk).update(is_superuser=True, double_auth_depuis=timezone.now())
        self.entrer(admin)
        return self.client.get(reverse("reglages_verifications"))

    def test_version_lue_dans_compose(self):
        compose = (settings.BASE_DIR / "compose.yaml").read_text()
        with patch.object(versions, "ACTUELLE", versions._image[1]):
            self.assertIsNotNone(versions.analyser(versions.ACTUELLE))
            self.assertIn(f"image: ghcr.io/{versions.DEPOT}:{versions.ACTUELLE}\n", compose)

    def test_ordre_des_versions(self):
        ordre = ["0.1.0-beta", "0.1.0-beta.2", "0.1.0", "0.2.0-alpha.2", "0.2.0-alpha.10", "0.2.0-beta.1", "0.2.0-rc.1", "0.2.0", "0.10.0"]
        self.assertEqual(sorted(reversed(ordre), key=versions.analyser), ordre)
        for faux in ("", "0.2", "beta", "0.2.0-alpha.8/../x", "0.2.0\n", "٣.0.0"):
            self.assertIsNone(versions.analyser(faux), faux)

    def test_canal_de_la_version_installee(self):
        for actuelle, version, attendu in [
            ("0.2.0-alpha.8", "0.2.0-alpha.9", True), ("0.2.0-alpha.8", "0.2.0", True), ("0.2.0-alpha.8", "0.2.0-alpha.8", False),
            ("0.2.0-alpha.8", "0.1.5", False), ("0.1.0", "0.2.0-beta.1", False), ("0.1.0", "0.2.0", True), ("", "0.2.0", False),
            ("0.2.0-beta.1", "0.3.0-alpha.1", False), ("0.2.0-beta.1", "0.2.0-rc.1", True), ("0.2.0-rc.1", "0.3.0-beta.1", True),
        ]:
            with self.subTest(actuelle=actuelle, version=version), patch.object(versions, "ACTUELLE", actuelle):
                self.assertIs(versions.proposable(version, versions.canal()), attendu)

    def test_canal_choisi_jamais_plus_ancien(self):
        for actuelle, canal, version, attendu in [
            ("0.2.0", "alpha", "0.3.0-alpha.1", True), ("0.2.0", "beta", "0.3.0-alpha.1", False), ("0.2.0", "beta", "0.3.0-beta.1", True),
            ("0.2.0-alpha.8", "stable", "0.1.5", False), ("0.2.0-alpha.8", "stable", "0.2.0-alpha.9", False), ("0.2.0-alpha.8", "stable", "0.2.0", True),
        ]:
            with self.subTest(actuelle=actuelle, canal=canal, version=version), patch.object(versions, "ACTUELLE", actuelle):
                self.assertIs(versions.proposable(version, canal), attendu)

    def test_changer_de_canal(self):
        self.page()
        url = reverse("reglages_versions")

        def regler(**champs):
            form = self.client.get(url).context["form"]
            actuels = {n: v for n in form.fields if (v := form[n].value()) is not None and v is not False and v != ""}  # 0 == False : lundi se garde
            reponse = self.client.post(url, actuels | champs, follow=True)
            self.assertRedirects(reponse, url)
            return [str(m) for m in reponse.context["messages"]][1:]

        VersionPubliee.objects.create(pk=1, version="0.2.0-alpha.9", essai_le=timezone.localdate(), lue_le=timezone.localdate())
        self.assertEqual(regler(), [])
        self.assertEqual(Instance.objects.get().canal_versions, "")  # pas touché : suit toujours la version installée
        self.assertTrue(VersionPubliee.objects.exists())
        (retour,) = regler(canal_versions="stable")
        self.assertIn("revenir à une version plus ancienne", retour)
        self.assertFalse(VersionPubliee.objects.exists())  # nouvelle recherche sans attendre demain
        self.assertContains(self.client.get(reverse("reglages_verifications")), "moins stable que ce canal")
        instable, retour = regler(canal_versions="beta")
        self.assertIn("non stables", instable)
        (instable,) = regler(canal_versions="alpha")
        self.assertIn("non stables", instable)
        self.assertNotContains(self.client.get(reverse("reglages_verifications")), "moins stable que ce canal")

    def test_actualiser(self):
        url = reverse("reglages_verifications_actualiser")
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertContains(self.page(), url)
        self.assertEqual(self.client.get(url).status_code, 405)
        VersionPubliee.objects.create(pk=1, essai_le=timezone.localdate())
        with self.github("v0.2.0-alpha.9") as ouvrir:
            page = self.client.post(url, follow=True)
            self.client.post(url)  # aussitôt après : GitHub n'est pas rappelé
        self.assertEqual(ouvrir.call_count, 2)  # la liste, puis le journal des changements
        self.assertContains(page, "Avertissements actualisés.")
        self.assertContains(page, "Version disponible : 0.2.0-alpha.9")

    def test_appels_puis_page(self):
        with self.github("v0.2.0-alpha.9", "v0.3.0", "autre", "v0.1.0-beta.2") as ouvrir:
            call_command("check_version")
            call_command("check_version")  # une seule fois par jour
        self.assertEqual([a.args[0].full_url for a in ouvrir.call_args_list], [
            "https://api.github.com/repos/liturgical-music-planner/lmp/releases?per_page=100",
            "https://api.github.com/repos/liturgical-music-planner/lmp/contents/CHANGELOG.md?ref=v0.3.0",
        ])
        for appel in ouvrir.call_args_list:
            self.assertEqual(appel.args[0].headers.keys(), {"User-agent", "Accept"})
            self.assertEqual(appel.args[0].headers["User-agent"], "liturgical-music-planner")
            self.assertEqual(appel.kwargs, {"timeout": versions.DELAI})
        page = self.page()
        self.assertContains(page, "Version disponible : 0.3.0")
        self.assertContains(page, "image: ghcr.io/liturgical-music-planner/lmp:0.3.0")
        self.assertContains(page, "/0.3/installation/mise-a-jour.html")
        self.assertContains(page, "Trois &lt;script&gt;")
        self.assertContains(page, "Deux")
        self.assertNotContains(page, "Ancien")
        with patch.object(versions, "ACTUELLE", "0.3.0"):  # mise à jour faite : plus rien à proposer
            self.assertNotContains(self.client.get(reverse("reglages_verifications")), "Version disponible")

    def test_nouvel_essai_le_lendemain(self):
        VersionPubliee.objects.create(pk=1, essai_le=timezone.localdate() - timedelta(days=1))
        with self.github("v0.2.0-alpha.8") as ouvrir:
            versions.verifier()
        self.assertEqual(ouvrir.call_count, 1)  # rien de plus récent : le journal n'est pas lu
        self.assertContains(self.page(), "Aucune version plus récente.")

    def test_echec_garde_la_version_connue(self):
        hier = timezone.localdate() - timedelta(days=1)
        erreur = urllib.error.HTTPError("https://api.github.com/", 302, "", {}, BytesIO())
        for autres in (
            {"side_effect": erreur}, {"side_effect": TimeoutError()}, {"return_value": BytesIO(b"<html>")}, {"return_value": BytesIO(b'{"message": "x"}')},
            {"return_value": BytesIO(b"\xff")}, {"return_value": BytesIO(b" " * (versions.TAILLE_MAX + 1))},
        ):
            with self.subTest(autres):
                VersionPubliee.objects.update_or_create(pk=1, defaults={"essai_le": hier, "lue_le": hier, "version": "0.2.0-alpha.9"})
                with self.github(**autres):
                    versions.verifier()
                suivi = VersionPubliee.objects.get()
                self.assertEqual((suivi.essai_le, suivi.lue_le, suivi.version), (timezone.localdate(), hier, "0.2.0-alpha.9"))
        self.assertContains(self.page(), "pas répondu comme prévu")

    def test_delai_total(self):
        with self.github(), patch.object(versions, "monotonic", side_effect=[0, versions.DELAI + 1]), self.assertRaises(versions.Injoignable):
            versions.chercher()

    def test_jamais_si_desactive_en_demonstration_ou_en_test(self):
        VersionPubliee.objects.create(pk=1, version="0.3.0")
        with self.github() as ouvrir:
            for reglage in ({"DEMO": True}, {"GITHUB_COUPE": True}):
                with override_settings(**reglage):
                    versions.verifier()
                    self.assertNotIn("disponible", versions.etat())
            Instance.objects.update(verifier_version=False)
            versions.verifier()
        ouvrir.assert_not_called()
        page = self.page()
        self.assertContains(page, "La recherche de nouvelles versions est désactivée.")
        self.assertNotContains(page, "Version disponible")

    def test_reglage_reserve_aux_administrateurs(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        form = self.client.get(reverse("reglages_versions")).context["form"]
        self.assertTrue(form.fields["verifier_version"].disabled)
        self.assertTrue(form.fields["canal_versions"].disabled)
        self.assertTrue(form.initial["verifier_version"])


class DemarrageSansCleTests(SimpleTestCase):
    def test_le_message_dit_quoi_faire(self):
        env = {**os.environ, "CLE_SECRETE": ""}
        sortie = subprocess.run([sys.executable, "-c", "import config.settings"], cwd=settings.BASE_DIR, env=env, capture_output=True, text=True)
        self.assertEqual(sortie.returncode, 1)
        self.assertIn("Renseignez-la dans le fichier .env", sortie.stderr)


class AssistantConfigurationTests(Base):
    def setUp(self):
        super().setUp()
        call_command("create_admin", "chef@exemple.org", "--first-name=Chef", "--last-name=Test", stdout=mock.Mock())
        self.entrer(Utilisateur.objects.get(email="chef@exemple.org"))
        self.client.post(reverse("assistant"))

    def repondre(self, ecran, **donnees):
        reponse = self.client.post(reverse("assistant_ecran", args=[ecran]), donnees)
        self.assertEqual(reponse.status_code, 302, reponse.context and reponse.context["form"].errors)

    def appliquer(self):
        self.assertRedirects(self.client.post(reverse("assistant_ecran", args=["recapitulatif"])), reverse("reglages"))

    def test_administrateur_seulement(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        for adresse in (reverse("assistant"), reverse("assistant_ecran", args=["identite"])):
            self.assertEqual(self.client.get(adresse).status_code, 403)

    def test_tous_les_ecrans_s_affichent_et_se_passent(self):
        for ecran in ECRANS:
            with self.subTest(ecran):
                self.assertEqual(self.client.get(reverse("assistant_ecran", args=[ecran])).status_code, 200)
                if ecran not in ("recapitulatif", "serveur", "sauvegardes"):
                    self.repondre(ecran, passer="")
        self.assertContains(self.client.get(reverse("assistant_ecran", args=["recapitulatif"])), "Rien ne change.")

    def test_retour_depuis_le_serveur_d_e_mails(self):
        self.client.get(reverse("assistant_ecran", args=["serveur"]))
        self.assertContains(self.client.get(reverse("reglages_serveur_email")), reverse("assistant_ecran", args=["serveur"]))

    def test_lignes_d_offices_vides_ignorees(self):
        lignes = {"h-TOTAL_FORMS": "3", "h-INITIAL_FORMS": "0"}
        for n in range(3):
            lignes |= {f"h-{n}-nom": "", f"h-{n}-jour": "0", f"h-{n}-heure": "", f"h-{n}-lieu": ""}
        self.repondre("offices", **lignes)

    def habitude(self, **autres):
        return {"h-TOTAL_FORMS": "1", "h-INITIAL_FORMS": "0", "h-0-nom": "Messe d'essai", "h-0-jour": "6", "h-0-heure": "10:30", "h-0-lieu": "", "semaines": "4", **autres}

    def test_offices_deja_la_comparent_le_lieu(self):
        Lieu.objects.create(nom="Chapelle")
        Lieu.objects.create(nom="Crypte")
        for lieu, total in (("Chapelle", 4), ("Crypte", 8), ("Chapelle", 8), ("", 8)):
            self.client.post(reverse("assistant"))
            self.repondre("offices", **self.habitude(**{"h-0-lieu": lieu}))
            self.appliquer()
            self.assertEqual(Office.objects.filter(type__nom="Messe d'essai").count(), total, lieu)

    def test_lieu_renomme_ou_retire_entre_deux_ecrans(self):
        lieu = Lieu.objects.create(nom="Chapelle")
        self.repondre("offices", **self.habitude(**{"h-0-lieu": "Chapelle"}))
        self.repondre("lieux", **{f"n{lieu.pk}": "Oratoire"})
        self.assertContains(self.client.get(reverse("assistant_ecran", args=["recapitulatif"])), "Lieu introuvable : Chapelle")
        self.client.post(reverse("assistant"))
        self.repondre("offices", **self.habitude(**{"h-0-lieu": "Chapelle"}))
        self.appliquer()
        self.client.post(reverse("assistant"))
        self.repondre("lieux", **{f"n{lieu.pk}": "Oratoire"})
        self.assertContains(self.client.get(reverse("assistant_ecran", args=["offices"])), '<option value="Oratoire" selected>')

    def test_echange_de_noms_refuse(self):
        a, b = Lieu.objects.create(nom="Chapelle"), Lieu.objects.create(nom="Crypte")
        reponse = self.client.post(reverse("assistant_ecran", args=["lieux"]), {f"n{a.pk}": "Crypte", f"n{b.pk}": "Chapelle"})
        self.assertContains(reponse, "déjà porté par un autre")

    def test_durees_demandees_sur_leur_seul_ecran(self):
        for nom in ("contact", "mentions"):
            form = self.client.get(reverse("assistant_ecran", args=[nom])).context["form"]
            self.assertNotIn("duree_office_ancien", [c.name for c in form.visible_fields()], nom)
        form = self.client.get(reverse("assistant_ecran", args=["durees"])).context["form"]
        self.assertIn("duree_office_ancien", [c.name for c in form.visible_fields()])

    def test_contact_seul_garde_le_rappel_des_durees(self):
        self.repondre("contact", dpo_contact="dpo@exemple.org")
        self.appliquer()
        instance = Instance.objects.get()
        self.assertEqual((instance.dpo_contact, instance.durees_donnees), ("dpo@exemple.org", {}))

    def test_rien_avant_appliquer_puis_tout_sans_doublon(self):
        Lieu.objects.create(nom="Chapelle")
        nom = Instance.objects.get().nom
        png = SimpleUploadedFile("l.png", b"\x89PNG\r\n\x1a\n" + b"0" * 20)
        habitude = {"h-TOTAL_FORMS": "1", "h-INITIAL_FORMS": "0", "h-0-nom": "Messe d'essai", "h-0-jour": "6", "h-0-heure": "10:30", "h-0-lieu": "Église neuve", "semaines": "4"}

        def parcours():
            self.repondre("identite", nom="Paroisse d'essai", service="")
            self.repondre("lieux", nouveaux="Église neuve\nchapelle")
            self.repondre("postes", nouveaux="Sonneur")
            self.repondre("offices", **habitude)
            grille = self.client.get(reverse("assistant_ecran", args=["besoins"])).context["form"]
            saisie = {cle: actuel for cle, (_o, _p, actuel) in grille.cases.items()}
            saisie.update({cle: 2 for cle, (o, p, _a) in grille.cases.items() if (o, p) == ("Messe d'essai", "Sonneur")})
            self.repondre("besoins", **saisie)

        parcours()
        self.repondre("logo", logo=png)
        self.repondre("contact", dpo_contact="dpo@exemple.org")
        self.repondre("repertoire", feuille_chants=Instance.objects.get().feuille_chants, partitions_protegees="on")
        self.repondre("durees", **{n: 7 for n in self.client.get(reverse("assistant_ecran", args=["durees"])).context["form"].fields})
        recapitulatif = self.client.get(reverse("assistant_ecran", args=["recapitulatif"]))
        self.assertContains(recapitulatif, "Sonneur")
        self.assertEqual(Instance.objects.get().nom, nom)
        self.assertFalse(TypeOffice.objects.filter(nom="Messe d'essai").exists())
        self.assertEqual(Lieu.objects.count(), 1)

        self.appliquer()
        instance = Instance.objects.get()
        self.assertEqual((instance.nom, instance.dpo_contact, bool(instance.logo)), ("Paroisse d'essai", "dpo@exemple.org", True))
        self.assertEqual(sorted(Lieu.objects.values_list("nom", flat=True)), ["Chapelle", "Église neuve"])
        offices = Office.objects.filter(type__nom="Messe d'essai")
        self.assertEqual(offices.count(), 4)
        self.assertEqual({o.lieu.nom for o in offices}, {"Église neuve"})
        self.assertFalse(offices.filter(publie=True).exists())
        self.assertTrue(instance.partitions_protegees)
        self.assertEqual(set(instance.durees_donnees.values()), {7})
        self.assertEqual(Poste.objects.filter(office__in=offices, fonction__nom="Sonneur").count(), 8)

        comptes = lambda: [m.objects.count() for m in (Lieu, Fonction, TypeOffice, Office, Poste)]
        avant = comptes()
        self.client.post(reverse("assistant"))
        parcours()
        self.appliquer()
        self.assertEqual(comptes(), avant)


class FeuilleDeStyleTests(SimpleTestCase):
    def test_pas_de_classe_redeclaree(self):
        """Une classe réutilisée pour autre chose change tous les écrans : un seul `display` par `.nom` hors @media."""
        css = re.sub(r"/\*.*?\*/", "", (Path(__file__).parent / "static/socle/style.css").read_text(), flags=re.S)
        profondeur, selecteur, vues = 0, "", []
        for morceau in re.split(r"([{}])", css):
            if morceau in ("{", "}"):
                profondeur += 1 if morceau == "{" else -1
            elif profondeur == 0:
                selecteur = morceau.split(";")[-1].strip()
            elif profondeur == 1 and not selecteur.startswith("@") and re.search(r"(^|;)\s*display\s*:", morceau):
                vues += [s.strip() for s in selecteur.split(",") if re.fullmatch(r"\s*\.[\w-]+\s*", s)]
        self.assertIn(".actions", vues)  # la lecture de la feuille fonctionne
        self.assertEqual(sorted({s for s in vues if vues.count(s) > 1}), [])
