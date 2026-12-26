import json
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from importlib import import_module
from io import BytesIO
from threading import Barrier
from unittest import mock

from django import forms
from django.apps import apps
from django.contrib.auth.models import Group, Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.core import mail
from django.db.models import ProtectedError
from django.test import Client, RequestFactory, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.timezone import localdate, localtime, make_aware, now
from PIL import Image
from pypdf import PdfReader

from planning.acces import creer
from planning.models import Exterieur, Lien, Office
from planning.rappels import rappeler
from planning.tests import PlanningBase
from socle.export import exporter
from socle import debit, donnees
from socle.depart import anonymiser
from socle.droits import droits
from socle.models import Instance, Journal, Lieu, Notification, Utilisateur
from socle.tests import avec_mail

from .forms import ChampPhotos
from .inventaire import lire_composition
from .models import Entretien, Facteur, Orgue, Photo, Reservation, Signalement, Usage
from .occupation import vaguement

JOUR = "2100-03-08"  # un lundi


class OrguesBase(PlanningBase):
    def setUp(self):
        super().setUp()
        # Un TestCase ne valide jamais sa transaction : les réponses par e-mail partent tout de suite.
        immediat = mock.patch("orgues.views.on_commit", side_effect=lambda f: f())
        immediat.start()
        self.addCleanup(immediat.stop)
        self.lieu = Lieu.objects.create(nom="Église")
        self.orgue = Orgue.objects.create(nom="Grand orgue", lieu=self.lieu)
        self.gestion = self.compte("gestion@exemple.org", modele="Gestion des orgues")
        self.ana = self.compte("ana@exemple.org", modele="Organiste")
        self.bob = self.compte("bob@exemple.org", modele="Organiste")
        self.maitre = self.compte("chef@exemple.org", modele="Maître de chapelle")

    def lire(self, nom, /, *args, **parametres):
        return self.client.get(reverse(nom, args=args), parametres)

    def envoyer(self, nom, /, *args, **donnees):
        return self.client.post(reverse(nom, args=args), donnees, follow=True)

    def regler(self, **champs):
        Instance.objects.update(**champs)

    def reserver(self, qui, de="14:00", a="15:00", **champs):
        """Renvoie la réservation créée, ou None si elle est refusée."""
        self.entrer(qui)
        avant = set(Reservation.objects.values_list("pk", flat=True))
        donnees = {"orgue": self.orgue.pk, "date": JOUR, "de": de, "a": a, "nature": "travail"} | champs
        self.page = self.envoyer("reservation_creer", **donnees)
        return Reservation.objects.exclude(pk__in=avant).first()

    def office(self, heure="10:00", jour=JOUR, **champs):
        """Renvoie les offices créés, aucun s'ils sont refusés."""
        self.entrer(self.maitre)
        avant = set(Office.objects.values_list("pk", flat=True))
        donnees = {"type": self.messe.pk, "date": jour, "heure": heure, "lieu": self.lieu.pk} | champs
        self.page = self.envoyer("office_creer", **donnees)
        return list(Office.objects.exclude(pk__in=avant))

    def tenter(self, office, **champs):
        """Comme `modifier`, quand un refus est attendu."""
        form = self.lire("office_modifier", office.pk).context["form"]
        donnees = {c.name: c.value() for c in form if c.value() is not None and c.value() is not False} | champs
        return self.client.post(reverse("office_modifier", args=[office.pk]), donnees)

    def avis(self, qui):
        return [n.texte for n in Notification.objects.filter(destinataire=qui)]


class MineurTests(OrguesBase):
    def test_mineur_sans_autorisation_ne_reserve_pas(self):
        from datetime import timedelta

        from django.utils.timezone import localdate

        Utilisateur.objects.filter(pk=self.ana.pk).update(mineur=True, majeur_le=localdate() + timedelta(days=100))
        self.assertIsNone(self.reserver(self.ana))
        self.assertContains(self.page, "autorisation des responsables manquante")
        Utilisateur.objects.filter(pk=self.ana.pk).update(mineur=False)
        self.assertIsNotNone(self.reserver(self.ana))


class DroitsTests(OrguesBase):
    def test_modeles_de_depart(self):
        def siens(compte):
            return {d for d in droits(compte) if "orgue" in d or "reservants" in d}

        self.assertEqual(siens(self.ana), {"orgues.voir_orgues", "orgues.reserver_orgue", "orgues.signaler"})
        self.assertEqual(siens(self.gestion), {"orgues.voir_orgues", "orgues.gerer_orgues", "orgues.voir_reservants"})
        self.assertEqual(siens(self.maitre), siens(self.ana) | siens(self.gestion))
        self.assertIn("socle.regler_orgues", droits(self.compte("tech@exemple.org", modele="Administrateur technique")))

    def test_pages_fermees(self):
        r = self.reserver(self.ana)
        self.entrer(self.compte("chantre@exemple.org", modele="Chantre"))
        for nom, args in (("orgues", []), ("orgues_fiches", []), ("orgue", [self.orgue.pk]), ("reservation_creer", [])):
            self.assertEqual(self.lire(nom, *args).status_code, 403, nom)
        self.entrer(self.bob)
        for nom, args in (("orgues_demandes", []), ("orgue_creer", []), ("orgue_modifier", [self.orgue.pk]), ("orgue_supprimer", [self.orgue.pk])):
            self.assertEqual(self.lire(nom, *args).status_code, 403, nom)
        self.assertEqual(self.envoyer("reservation_traiter", r.pk, accepte="1").status_code, 403)
        self.assertEqual(self.envoyer("reservation_annuler", r.pk).status_code, 404)  # celle d'une autre personne
        self.assertTrue(Reservation.objects.exists())

    def test_qui_a_reserve(self):
        self.reserver(self.ana, note="Widor")
        self.assertContains(self.lire("orgues", date=JOUR), "ana Test")
        self.entrer(self.bob)
        page = self.lire("orgues", date=JOUR)
        self.assertNotContains(page, "ana Test")
        self.assertNotContains(page, "Widor")
        self.assertContains(page, "Réservé")
        self.entrer(self.gestion)
        self.assertContains(self.lire("orgues", date=JOUR), "ana Test")


class FichesTests(OrguesBase):
    def test_creer_archiver_supprimer(self):
        self.entrer(self.gestion)
        self.envoyer("orgue_creer", nom="Orgue de chœur", lieu=self.lieu.pk, note="Secret")
        choeur = Orgue.objects.get(nom="Orgue de chœur")
        self.assertContains(self.lire("orgue", choeur.pk), "Secret")
        self.entrer(self.ana)
        self.assertNotContains(self.lire("orgue", choeur.pk), "Secret")
        r = self.reserver(self.ana)
        self.entrer(self.gestion)
        self.envoyer("orgue_supprimer", self.orgue.pk)  # il a servi
        self.envoyer("orgue_archiver", self.orgue.pk, archive="1")
        self.orgue.refresh_from_db()
        self.assertFalse(self.orgue.archive)  # une réservation attend
        self.envoyer("reservation_annuler", r.pk)
        self.envoyer("orgue_archiver", self.orgue.pk, archive="1")
        self.assertIsNone(self.reserver(self.ana))
        self.entrer(self.gestion)
        self.envoyer("orgue_supprimer", choeur.pk)
        self.assertEqual(list(Orgue.objects.all()), [self.orgue])


    def test_liens_vers_l_inventaire(self):
        self.entrer(self.gestion)
        self.assertContains(self.lire("orgue_creer"), '<a href="https://inventaire-des-orgues.fr/" target="_blank" rel="noopener noreferrer">', count=2)
        Orgue.objects.filter(pk=self.orgue.pk).update(inventaire="https://inventaire-des-orgues.fr/detail/exemple/")
        page = self.lire("orgue", self.orgue.pk)
        self.assertContains(page, "#sortant")
        self.assertNotContains(page, "↗")

    def test_inventaire(self):
        self.entrer(self.gestion)
        bonne = "https://inventaire-des-orgues.fr/detail/orgue-exemple-eglise-saint-jean-fr-00000-exempl-stjean1-t/"
        for adresse in ("javascript:alert(1)", "https://exemple.org/detail/orgue/", "https://inventaire-des-orgues.fr.exemple.org/detail/a/", bonne):
            self.envoyer("orgue_modifier", self.orgue.pk, nom="Grand orgue", lieu=self.lieu.pk, inventaire=adresse)
            self.orgue.refresh_from_db()
            self.assertEqual(self.orgue.inventaire, bonne if adresse == bonne else "")
        self.assertContains(self.lire("orgue", self.orgue.pk), f'href="{bonne}"')


class ImportTests(OrguesBase):
    """Réponse réduite à l'essentiel, de même forme que celle du site."""

    VIDE = dict.fromkeys(
        "resume emplacement etat proprietaire references_palissy diapason temperament transmission_notes transmission_commentaire "
        "tirage_jeux tirage_commentaire buffet console sommiers soufflerie commentaire_tuyauterie".split()
    ) | {"claviers": [], "accessoires": [], "evenements": [], "sources": []}
    JEU = {"type": {"nom": "Montre", "hauteur": "8"}, "commentaire": None, "configuration": None}
    EVENEMENT = {"annee_fin": None, "circa": False, "resume": ""}
    FICHE = VIDE | {
        "emplacement": "Tribune",
        "etat": "tres_bon",
        "transmission_notes": "electro_pneumatique",
        "buffet": "<p>Chêne&nbsp;massif<br></p><p>&lt;script&gt;alert(1)&lt;/script&gt;\0\u200b</p>",
        "claviers": [
            {"type": "Grand-Orgue", "etendue": "C1-G5", "is_expressif": False, "commentaire": None, "jeux": [JEU]},
            {"type": "Récit", "etendue": None, "is_expressif": True, "commentaire": None, "jeux": [JEU | {"configuration": "dessus"}]},
        ],
        "accessoires": ["Tirasse I"],
        "evenements": [
            EVENEMENT | {"annee": 1950, "type": "reparation", "facteurs": ["Martin"], "resume": "Sommiers"},
            EVENEMENT | {"annee": 1873, "type": "construction", "facteurs": ["Cavaillé-Coll Aristide"], "circa": True},
        ],
    }

    def setUp(self):
        super().setUp()
        Orgue.objects.update(inventaire="http://www.inventaire-des-orgues.fr/detail/orgue-essai-fr-1-a1-c/?x=1#jeux")
        self.entrer(self.gestion)

    def importer(self, reponse=None, qui=None, remplacer="", **options):
        contenu = reponse if isinstance(reponse, bytes) else json.dumps(reponse or self.FICHE).encode()
        with mock.patch("orgues.inventaire.ouvrir", **(options or {"return_value": BytesIO(contenu)})) as self.ouvrir:
            self.page = self.envoyer("orgue_importer", self.orgue.pk, remplacer=remplacer)
        self.orgue.refresh_from_db()

    def test_importer(self):
        self.importer()
        self.assertEqual(self.ouvrir.call_args[0][0].full_url, "https://inventaire-des-orgues.fr/detail/orgue-essai-fr-1-a1-c/?format=json")
        o = self.orgue
        self.assertEqual((o.facteur, Facteur.objects.count()), ("", 0))  # constructeurs : cités dans l'historique seulement
        self.assertEqual(o.composition, "Grand-Orgue (C1-G5)\nMontre 8\n\nRécit (expressif)\nMontre 8 (dessus)\n\nAccessoires : Tirasse I")
        self.assertEqual(o.historique, "vers 1873 : construction (Cavaillé-Coll Aristide)\n\n1950 : réparation (Martin)\nSommiers")
        self.assertIn("Emplacement : Tribune\nÉtat : très bon, tout à fait jouable\nTransmission des notes : électro-pneumatique", o.caracteristiques)
        self.assertIn("Buffet : Chêne massif\n<script>alert(1)</script>", o.caracteristiques)
        self.assertEqual(o.importe_le, localdate())
        self.assertNotContains(self.page, "<script>alert")
        self.assertContains(self.page, "Licence Ouverte 2.0")

    def test_composition_en_colonnes(self):
        composition = """Grand-Orgue (C1-G5, expressif, II)
Quinte 2 2/3 (Sur appel d'anches (GO))
Tierce 1 3/5
Plein-Jeu  IV-V
Voix céleste

Pédale
Flûte 16'

Accessoires : Tirasse I, Combinaisons (4, réglables)
Trémolo"""
        claviers, accessoires = lire_composition(composition.replace("\n", "\r\n"))
        self.assertEqual(
            claviers,
            [
                {
                    "numero": "II",
                    "nom": "Grand-Orgue",
                    "detail": "C1-G5, expressif",
                    "jeux": [
                        ("Quinte", "2 2/3", "Sur appel d'anches (GO)"),
                        ("Tierce", "1 3/5", ""),
                        ("Plein-Jeu", "IV-V", ""),
                        ("Voix céleste", "", ""),
                    ],
                },
                {"numero": "", "nom": "Pédale", "detail": "", "jeux": [("Flûte", "16'", "")]},
            ],
        )
        self.assertEqual(accessoires, ["Tirasse I", "Combinaisons (4, réglables)", "Trémolo"])
        Orgue.objects.update(composition=composition)
        page = self.lire("orgue", self.orgue.pk)
        self.assertContains(page, "<h3>II Grand-Orgue</h3>", html=True)
        self.assertContains(page, '<details class="carte texte composition"><summary><h2>Composition</h2>')  # repliée
        self.assertContains(page, "Combinaisons (4, réglables)")

    def test_composition_en_texte_libre(self):
        libre = "Deux claviers et pédalier.\n\nAccessoires : <b>Tirasse</b>"
        self.assertEqual(lire_composition(libre), ([], []))
        self.assertEqual(lire_composition(""), ([], []))
        Orgue.objects.update(composition=libre)
        page = self.lire("orgue", self.orgue.pk)
        self.assertContains(page, "<p>Deux claviers et pédalier.</p>", html=True)
        self.assertContains(page, "Accessoires : &lt;b&gt;Tirasse")

    def test_reimporter_demande_confirmation(self):
        self.assertNotContains(self.lire("orgue", self.orgue.pk), "data-confirmer=\"Importer")
        Orgue.objects.update(composition="Corrigée", consignes="Clé", caracteristiques="À la main")
        self.assertContains(self.lire("orgue", self.orgue.pk), "data-confirmer=\"Importer")
        self.importer()
        self.ouvrir.assert_not_called()
        self.assertEqual(self.orgue.composition, "Corrigée")
        self.importer(self.VIDE | {"claviers": self.FICHE["claviers"]}, remplacer="1")
        self.assertIn("Grand-Orgue", self.orgue.composition)
        self.assertEqual((self.orgue.consignes, self.orgue.caracteristiques), ("Clé", "À la main"))  # l'Inventaire n'en dit rien

    def test_rien_a_importer(self):
        self.importer(self.VIDE)
        self.assertContains(self.page, "encore vide")
        pannes = [{"side_effect": TimeoutError}, *({"return_value": BytesIO(x)} for x in (b"<html>", b"[]", b"{}", b'{"evenements": 3}'))]
        for options in pannes:
            with self.subTest(options):
                self.importer(**options)
                self.assertContains(self.page, "ne répond pas")
        self.assertFalse(self.orgue.rempli or self.orgue.importe_le)

    def test_droits(self):
        self.entrer(self.ana)
        self.assertNotContains(self.lire("orgue", self.orgue.pk), reverse("orgue_importer", args=[self.orgue.pk]))
        self.importer()
        self.assertEqual(self.page.status_code, 403)
        self.entrer(self.gestion)
        Orgue.objects.update(inventaire="")
        self.importer()
        self.assertEqual(self.page.status_code, 404)
        self.ouvrir.assert_not_called()

    def test_changer_de_fiche_retire_la_source(self):
        self.importer()
        self.envoyer("orgue_modifier", self.orgue.pk, nom="Grand orgue", lieu=self.lieu.pk, inventaire="")
        self.orgue.refresh_from_db()
        self.assertIsNone(self.orgue.importe_le)


class ReservationTests(OrguesBase):
    def test_ouvrir(self):
        """Aussi celle d'un groupe, qui n'est dans « Mes réservations » de personne."""
        groupe = self.reserver(self.gestion, groupe="Chorale de Lyon", contact="04 00 00 00 00")
        adresse = reverse("reservation", args=[groupe.pk])
        self.assertContains(self.lire("orgues", date=JOUR), adresse)
        page = self.client.get(adresse)
        self.assertContains(page, "04 00 00 00 00")
        self.assertContains(page, reverse("reservation_annuler", args=[groupe.pk]))
        mienne = self.reserver(self.ana, "16:00", "17:00")
        page = self.lire("orgues", date=JOUR)
        self.assertNotContains(page, adresse)
        self.assertContains(page, reverse("reservation", args=[mienne.pk]))
        self.assertEqual(self.client.get(adresse).status_code, 404)
        self.assertContains(self.lire("reservation", mienne.pk), "Annuler la réservation")

    def test_directe(self):
        r = self.reserver(self.ana)
        self.assertEqual((r.personne, r.acceptee, localtime(r.debut).hour), (self.ana, True, 14))
        self.assertEqual(self.avis(self.gestion), [])
        self.assertIsNone(self.reserver(self.bob, "14:30", "16:00"))
        self.assertContains(self.page, "déjà pris : 14:00 – 15:00 (réservé)")
        self.assertTrue(self.reserver(self.bob, "15:00", "16:00"))  # elles se suivent

    def test_refus(self):
        for champs in ({"de": "15:00", "a": "14:00"}, {"de": "14:00", "a": "14:00"}, {"date": "2020-01-01"}, {"date": "2027-03-28", "de": "02:30", "a": "04:00"}):
            with self.subTest(champs):
                self.assertIsNone(self.reserver(self.ana, **champs))

    def test_pour_quelqu_un_d_autre(self):
        groupe = {"groupe": "Chorale de Lyon", "contact": "04 00 00 00 00", "nature": "travail"}
        self.assertEqual(self.reserver(self.ana, **groupe).titulaire, self.ana)  # sans le droit, champs ignorés
        self.assertEqual(self.reserver(self.gestion, "16:00", "17:00", **groupe).titulaire, "Chorale de Lyon")
        paul = Exterieur.objects.create(nom="Paul")
        self.assertEqual(self.reserver(self.gestion, "17:00", "18:00", exterieur=paul.pk).titulaire, paul)
        self.assertIsNone(self.reserver(self.gestion, "18:00", "19:00", exterieur=paul.pk, personne=self.ana.pk))
        self.assertTrue(self.reserver(self.gestion, "19:00", "20:00", personne=self.bob.pk))
        self.assertIn("réservé pour vous", self.avis(self.bob)[0])

    def test_revient_d_ou_l_on_vient(self):
        self.entrer(self.ana)
        for depart in ("?organ=&date=2100-03-01", f"?organ={self.orgue.pk}"):
            self.client.get(reverse("orgues") + depart)
            donnees = {"orgue": self.orgue.pk, "date": JOUR, "de": "14:00", "a": "15:00", "nature": "travail"}
            self.assertRedirects(self.client.post(reverse("reservation_creer"), donnees), reverse("orgues") + depart)
            Reservation.objects.all().delete()

    def test_demande_a_valider(self):
        self.regler(orgue_direct=False)
        a, b = self.reserver(self.ana), self.reserver(self.bob)  # une demande ne bloque pas le créneau
        self.assertEqual((a.acceptee, b.acceptee), (False, False))
        self.assertIn("ana Test demande", self.avis(self.gestion)[-1])
        self.assertContains(self.lire("orgues"), "En attente")
        self.entrer(self.gestion)
        self.envoyer("reservation_traiter", a.pk, accepte="1")
        self.assertContains(self.envoyer("reservation_traiter", b.pk, accepte="1"), "déjà pris")
        b.refresh_from_db()
        self.assertFalse(b.acceptee)
        self.envoyer("reservation_traiter", b.pk, accepte="0", motif="Voir ana")
        self.assertIn("acceptée", self.avis(self.ana)[0])
        self.assertIn("Motif : Voir ana", self.avis(self.bob)[0])
        self.assertEqual(list(Reservation.objects.filter(refusee=False)), [a])  # la demande refusée reste, marquée
        self.assertContains(self.envoyer("reservation_traiter", a.pk, accepte="0"), "déjà traitée")
        self.assertTrue(self.reserver(self.gestion, "16:00", "17:00").acceptee)

    def modifier(self, qui, reservation, **champs):
        """Renvoie une copie relue, après l'envoi du formulaire tel qu'il s'affiche, sauf `champs`."""
        self.entrer(qui)
        form = self.lire("reservation_modifier", reservation.pk).context["form"]
        donnees = {c.name: c.value() for c in form if c.value() is not None} | champs
        self.page = self.envoyer("reservation_modifier", reservation.pk, **donnees)
        return Reservation.objects.get(pk=reservation.pk)

    def test_modifier(self):
        r = self.reserver(self.ana)
        self.assertContains(self.lire("reservation", r.pk), reverse("reservation_modifier", args=[r.pk]))
        self.reserver(self.bob, "16:00", "17:00")
        r = self.modifier(self.ana, r, de="14:30", a="15:30")  # chevauche son ancien créneau
        self.assertEqual((localtime(r.debut).minute, r.personne, r.acceptee), (30, self.ana, True))
        self.assertEqual(localtime(self.modifier(self.ana, r, a="16:30").fin).hour, 15)
        self.assertContains(self.page, "déjà pris : 16:00 – 17:00 (réservé)")
        self.entrer(self.bob)
        self.assertEqual(self.lire("reservation_modifier", r.pk).status_code, 404)
        Reservation.objects.filter(pk=r.pk).update(debut=now() - timedelta(hours=2), fin=now() + timedelta(hours=1))
        self.entrer(self.ana)
        self.assertEqual(self.lire("reservation_modifier", r.pk).status_code, 404)  # commencée

    def test_modifier_par_la_gestion(self):
        r = self.reserver(self.ana)
        r = self.modifier(self.gestion, r, de="13:00")
        self.assertEqual(r.personne, self.ana)
        self.assertIn("modifiée", self.avis(self.ana)[0])
        n = len(self.avis(self.ana))
        self.modifier(self.gestion, r)  # rien de changé, personne n'est dérangé
        self.assertEqual(len(self.avis(self.ana)), n)
        self.ana.is_active = False
        self.ana.save()
        self.assertEqual(self.modifier(self.gestion, r, note="Clé").personne, self.ana)  # compte désactivé, gardé
        self.modifier(self.gestion, r, personne=self.bob.pk)
        self.assertIn("annulée", self.avis(self.ana)[0])
        self.assertIn("réservé pour vous", self.avis(self.bob)[0])
        groupe = self.reserver(self.gestion, "16:00", "17:00", groupe="Chorale de Lyon", contact="04")
        groupe = self.modifier(self.gestion, groupe, a="18:00")
        self.assertEqual((groupe.titulaire, groupe.contact, groupe.personne), ("Chorale de Lyon", "04", None))

    def test_modifier_redemande_l_accord(self):
        self.regler(orgue_direct=False)
        r = self.reserver(self.ana)
        self.assertFalse(self.modifier(self.gestion, r, a="15:30").acceptee)  # la modifier n'est pas l'accepter
        self.envoyer("reservation_traiter", r.pk, accepte="1")
        self.assertTrue(self.modifier(self.ana, r, note="Avec la chorale").acceptee)
        n = len(self.avis(self.gestion))
        self.assertFalse(self.modifier(self.ana, r, a="16:00").acceptee)
        self.assertEqual(len(self.avis(self.gestion)), n + 1)

    def test_modifier_pendant_que_la_gestion_accepte(self):
        self.regler(orgue_direct=False)
        r = self.reserver(self.ana)
        champs = {"acceptee": True, "traitee_le": now(), "suivi": "Horaires réduits"}
        with mock.patch("orgues.views.verrouiller", side_effect=lambda **_k: Reservation.objects.filter(pk=r.pk).update(**champs)):
            r = self.modifier(self.ana, r, note="Avec la chorale")
        self.assertEqual((r.note, {c: getattr(r, c) for c in champs}), ("Avec la chorale", champs))

    def test_modifier_la_note_d_un_creneau_en_conflit(self):
        r = self.reserver(self.ana)
        self.assertTrue(self.office("14:00"))
        self.assertEqual(self.modifier(self.ana, r, note="Je reste").note, "Je reste")

    def test_annuler(self):
        r = self.reserver(self.ana)
        self.envoyer("reservation_annuler", r.pk)
        self.assertFalse(Reservation.objects.exists())
        r = self.reserver(self.ana)
        Reservation.objects.update(debut=now() - timedelta(hours=2), fin=now() - timedelta(hours=1))
        self.envoyer("reservation_annuler", r.pk)
        self.assertTrue(Reservation.objects.filter(pk=r.pk).exists())  # passée
        r = self.reserver(self.ana)
        self.entrer(self.gestion)
        self.envoyer("reservation_annuler", r.pk)
        self.assertIn("annulée", self.avis(self.ana)[0])


class PasseTests(OrguesBase):
    def test_creneau_passe_se_note_mais_ne_se_supprime_pas(self):
        r = self.reserver(self.ana)
        debut = now() - timedelta(days=2)
        Reservation.objects.update(debut=debut, fin=debut + timedelta(hours=1))
        for qui in (self.ana, self.gestion):
            self.entrer(qui)
            self.envoyer("reservation_annuler", r.pk)
            self.assertNotContains(self.lire("reservation", r.pk), reverse("reservation_annuler", args=[r.pk]))
        self.envoyer("reservation_noter", r.pk, annulee="on", suivi="N'est pas venue")
        r.refresh_from_db()
        self.assertEqual((r.annulee, r.suivi), (True, "N'est pas venue"))
        self.assertIn("n'a pas eu lieu : non → oui", Journal.objects.get(niveau=30).detail)
        page = self.lire("orgues", orgue=self.orgue.pk, date=localdate(debut).isoformat())
        self.assertContains(page, "N&#x27;a pas eu lieu" if b"N&#x27;a pas eu lieu" in page.content else "N'a pas eu lieu")
        self.entrer(self.ana)
        self.assertContains(self.lire("reservation", r.pk), "est pas venue")
        self.assertEqual(self.lire("reservation_noter", r.pk).status_code, 403)

    def test_jour_charge_replie(self):
        for n in range(7):
            self.reserver(self.ana, de=f"{8 + n:02}:00", a=f"{8 + n:02}:30")
            _jour, visibles, reste = self.lire("orgues", orgue=self.orgue.pk, date=JOUR).context["jours"][0]
            self.assertEqual((len(visibles), len(reste)), (5, 2) if n == 6 else (n + 1, 0))
        self.assertContains(self.lire("orgues", organ=self.orgue.pk, date=JOUR), "Voir 2 de plus")

    def test_creneau_a_venir_ne_se_note_pas(self):
        r = self.reserver(self.ana)
        self.entrer(self.gestion)
        self.assertEqual(self.lire("reservation_noter", r.pk).status_code, 404)

    def test_entretien(self):
        self.entrer(self.gestion)
        for jours in (1, 0):
            e = Entretien.objects.create(orgue=self.orgue, date=localdate() - timedelta(days=jours), objet="Accord")
            self.envoyer("entretien_supprimer", e.pk)
            self.assertEqual(Entretien.objects.filter(pk=e.pk).exists(), jours == 1)


class OccupationTests(OrguesBase):
    def test_un_office_occupe_tous_les_orgues_de_son_lieu(self):
        choeur = Orgue.objects.create(nom="Orgue de chœur", lieu=self.lieu)
        ailleurs = Orgue.objects.create(nom="Positif", lieu=Lieu.objects.create(nom="Crypte"))
        [office] = self.office()
        for orgue, libre in ((self.orgue, False), (choeur, False), (ailleurs, True)):
            self.assertEqual(bool(self.reserver(self.ana, "10:30", "11:30", orgue=orgue.pk)), libre, orgue)
        Office.objects.update(annule=True)
        self.assertTrue(self.reserver(self.ana, "10:30", "11:30"))

    def test_temps_libre_autour(self):
        self.office()  # 10:00 – 11:00
        self.assertIsNone(self.reserver(self.ana, "09:00", "09:41"))
        self.assertTrue(self.reserver(self.ana, "09:00", "09:40"))
        self.assertTrue(self.reserver(self.ana, "11:00", "11:30"))
        Reservation.objects.all().delete()
        self.regler(orgue_avant=0, orgue_apres=15)
        self.assertTrue(self.reserver(self.ana, "09:00", "10:00"))
        self.assertIsNone(self.reserver(self.ana, "11:14", "12:00"))
        self.assertTrue(self.reserver(self.ana, "11:15", "12:00"))

    def test_brouillon_occupe_sans_se_montrer(self):
        self.office(titre="Messe du secret")
        self.entrer(self.ana)
        page = self.lire("orgues", date=JOUR)
        self.assertContains(page, "Occupé")
        self.assertNotContains(page, "Messe du secret")
        self.assertIsNone(self.reserver(self.ana, "10:00", "11:00"))
        self.assertContains(self.page, "(occupé)")
        self.assertNotContains(self.page, "Messe du secret")
        Office.objects.update(publie=True)
        self.assertContains(self.lire("orgues", date=JOUR), "Messe du secret")

    def test_office_prioritaire(self):
        r = self.reserver(self.ana, "10:30", "11:30")
        [office] = self.office()
        self.assertContains(self.page, "la réservation est en conflit")
        self.assertIn("en conflit avec un office", self.avis(self.ana)[0])
        self.assertEqual(self.avis(self.gestion), ["1 réservation d'orgue en conflit avec un office."])
        self.entrer(self.gestion)
        self.assertEqual(self.lire("orgues_demandes").context["conflits"], [r])
        self.entrer(self.maitre)
        self.modifier(office, titre="Messe")  # ni l'heure ni le lieu : rien à redire
        self.modifier(office, heure="17:00")
        self.assertEqual(len(self.avis(self.ana)), 1)
        self.assertEqual(self.lire("orgues_demandes").context["conflits"], [])
        self.modifier(office, heure="10:00")
        self.assertEqual(len(self.avis(self.ana)), 2)

    def test_toujours_bloquer(self):
        self.regler(orgue_conflits="bloquer")
        self.reserver(self.ana, "10:30", "11:30", date="2100-03-15")
        self.assertEqual(self.office(repetition="semaine", jusqu_au="2100-03-29"), [])  # toute la série
        self.assertContains(self.page, "15 mars 2100, 10:30 – 11:30")
        self.assertEqual(self.avis(self.ana), [])
        [office] = self.office("17:00", jour="2100-03-15")
        for champs in ({"heure": "10:00"}, {"duree": "30", "heure": "10:45"}):
            self.assertContains(self.tenter(office, **champs), "déjà réservé")
            office.refresh_from_db()
            self.assertEqual(localtime(office.debut).hour, 17)

    def test_toujours_bloquer_au_changement_de_lieu_et_au_retablissement(self):
        self.regler(orgue_conflits="bloquer")
        [sans_lieu] = self.office(lieu="")
        [annule] = self.office()
        self.envoyer("office_annuler", annule.pk, annule="1")
        self.assertTrue(self.reserver(self.ana, "10:30", "11:30"))
        self.entrer(self.maitre)
        self.assertContains(self.envoyer("office_annuler", annule.pk, annule="0"), "déjà réservé")
        annule.refresh_from_db()
        self.assertTrue(annule.annule)
        self.assertContains(self.tenter(sans_lieu, lieu=self.lieu.pk), "déjà réservé")
        sans_lieu.refresh_from_db()
        self.assertIsNone(sans_lieu.lieu)

    def test_seulement_avertir(self):
        self.regler(orgue_conflits="avertir")
        self.office()
        self.assertTrue(self.reserver(self.ana, "10:30", "11:30"))
        self.assertContains(self.page, "déjà pris")
        self.assertTrue(self.reserver(self.bob, "10:30", "11:30"))
        self.assertEqual(len(self.office("11:00")), 1)

    def test_reglages(self):
        self.entrer(self.compte("tech@exemple.org", modele="Administrateur technique"))
        self.assertContains(self.lire("reglages_orgues"), "Office prioritaire")
        self.envoyer("reglages_orgues", orgue_conflits="bloquer", orgue_avant="30", orgue_apres="5", delai_entretien="60")
        i = Instance.objects.get()
        self.assertEqual((i.orgue_direct, i.orgue_conflits, i.orgue_avant, i.orgue_apres), (False, "bloquer", 30, 5))


class LieuxLiesTests(OrguesBase):
    """Un événement dans l'église occupe aussi la crypte, pas l'inverse."""

    def setUp(self):
        super().setUp()
        self.crypte = Lieu.objects.create(nom="Crypte")
        self.lieu.occupe_aussi.add(self.crypte)
        self.positif = Orgue.objects.create(nom="Positif", lieu=self.crypte)

    def test_office(self):
        self.office(titre="Messe du secret")
        self.assertIsNone(self.reserver(self.ana, "10:30", "11:30", orgue=self.positif.pk))
        self.assertContains(self.page, "(occupé)")
        self.assertNotContains(self.page, "Messe du secret")
        self.office("17:00", lieu=self.crypte.pk)
        self.assertTrue(self.reserver(self.ana, "17:00", "18:00"))
        self.assertIsNone(self.reserver(self.ana, "17:00", "18:00", orgue=self.positif.pk))

    def test_reservation(self):
        self.assertTrue(self.reserver(self.ana))
        self.assertIsNone(self.reserver(self.bob, orgue=self.positif.pk))
        self.assertContains(self.page, "14:00 – 15:00 (réservé)")
        self.assertTrue(self.reserver(self.bob, "16:00", "17:00", orgue=self.positif.pk))
        self.assertTrue(self.reserver(self.ana, "16:00", "17:00"))
        choeur = Orgue.objects.create(nom="Orgue de chœur", lieu=self.lieu)
        self.assertTrue(self.reserver(self.bob, orgue=choeur.pk))  # deux orgues d'un même lieu ne se gênent pas

    def test_reserver_le_lieu_qui_occupe_avertit_sans_bloquer(self):
        self.assertTrue(self.reserver(self.bob, orgue=self.positif.pk))
        for conflits in ("priorite", "bloquer"):
            self.regler(orgue_conflits=conflits)
            r = self.reserver(self.ana)
            self.assertTrue(r and r.acceptee)
            self.assertContains(self.page, "où un orgue est déjà réservé : 14:00 – 15:00 (réservé)")
            r.delete()
        self.assertTrue(self.reserver(self.ana, "15:00", "16:00"))
        self.assertNotContains(self.page, "où un orgue est déjà réservé")

    def test_occupation_reciproque_bloque_toujours(self):
        self.crypte.occupe_aussi.add(self.lieu)
        self.assertTrue(self.reserver(self.bob, orgue=self.positif.pk))
        self.assertIsNone(self.reserver(self.ana))
        self.assertContains(self.page, "déjà pris")
        self.assertNotContains(self.page, "où un orgue est déjà réservé")

    def test_semaine(self):
        self.office()
        self.reserver(self.ana)
        self.entrer(self.bob)
        lignes = lambda orgue: [x for _j, a, b in self.lire("orgues", date=JOUR, organ=orgue.pk).context["jours"] for x in a + b]  # noqa: E731
        self.assertEqual((len(lignes(self.positif)), len(lignes(self.orgue))), (2, 2))
        self.reserver(self.bob, "16:00", "17:00", orgue=self.positif.pk)
        self.assertEqual((len(lignes(self.positif)), len(lignes(self.orgue))), (3, 2))
        self.assertContains(self.lire("orgues", date=JOUR, organ=self.positif.pk), '<small class="doux">Église</small>')

    def test_nouvel_office_gene_une_reservation_du_lieu_lie(self):
        r = self.reserver(self.ana, "10:30", "11:30", orgue=self.positif.pk)
        self.office()
        self.assertContains(self.page, "la réservation est en conflit")
        self.assertIn("en conflit avec un office", self.avis(self.ana)[0])
        self.entrer(self.gestion)
        self.assertEqual(self.lire("orgues_demandes").context["conflits"], [r])
        Office.objects.all().delete()
        self.regler(orgue_conflits="bloquer")
        self.assertEqual(self.office(), [])

    def test_formulaire_public_sans_detail(self):
        self.regler(orgue_public=True)
        jour = (localdate() + timedelta(days=30)).isoformat()
        self.office("14:30", jour=jour, titre="Messe du secret")
        usage = Usage.objects.get_or_create(nom="Mariage", defaults={"ordre": 1})[0]
        donnees = {"orgue": self.positif.pk, "date": jour, "de": "14:00", "a": "17:00", "accord": "on", "pour": usage.pk}
        page = Client().post(reverse("demander_orgue"), donnees | {"groupe": "Paroisse", "email": "jean@exemple.org", "contact": "0600000000"})
        self.assertContains(page, "déjà pris")
        self.assertNotContains(page, "Messe du secret")
        self.assertFalse(Reservation.objects.exists())


class FriseTests(OrguesBase):
    def frise(self, echelle="day", **parametres):
        return self.lire("orgues", view="timeline", scale=echelle, date=JOUR, **parametres)

    def test_une_ligne_par_orgue_groupees_par_lieu(self):
        Orgue.objects.create(nom="Positif", lieu=Lieu.objects.create(nom="Crypte"))
        self.office(titre="Messe du secret")
        self.reserver(self.ana, "14:00", "15:00")
        for echelle in ("day", "week", "month"):
            page = self.frise(echelle)
            self.assertEqual([(lieu.nom, [r["orgue"].nom for r in rangs]) for lieu, rangs in page.context["lieux"]], [("Crypte", ["Positif"]), ("Église", ["Grand orgue"])], echelle)
            crypte, eglise = (rangs[0]["barres"] for _lieu, rangs in page.context["lieux"])
            self.assertEqual((crypte, [b["genre"] for b in eglise]), ([], ["office", "reservation"]), echelle)
            self.assertContains(page, "Occupé")
            self.assertNotContains(page, "Messe du secret")

    def test_cliquer_un_vide_preremplit_la_reservation(self):
        self.entrer(self.ana)
        adresse = f"{reverse('reservation_creer')}?organ={self.orgue.pk}&amp;date={JOUR}"
        self.assertContains(self.frise(), f"{adresse}&amp;from=10:00&amp;to=11:00")
        self.assertContains(self.frise("month"), adresse)
        initial = self.lire("reservation_creer", organ=self.orgue.pk, date=JOUR, **{"from": "10:00", "to": "11:00"}).context["form"].initial
        self.assertEqual((initial["de"], initial["a"]), ("10:00", "11:00"))

    def test_sans_le_droit_de_reserver_aucun_vide_cliquable(self):
        lecteur = self.compte("lecteur@exemple.org")
        lecteur.user_permissions.add(Permission.objects.get(content_type__app_label="orgues", codename="voir_orgues"))
        self.entrer(lecteur)
        page = self.frise()
        self.assertContains(page, "Grand orgue")
        self.assertNotContains(page, 'class="frise-vide"')

    def test_creneaux_qui_se_chevauchent_sur_deux_couloirs(self):
        self.office()
        self.office()
        self.entrer(self.ana)
        [(_lieu, [rang])] = self.frise().context["lieux"]
        self.assertEqual([b["couloir"] for b in rang["barres"]], [0, 1])


class SuiviTests(OrguesBase):
    def test_signalement(self):
        self.entrer(self.ana)
        self.envoyer("signalement_creer", organ=self.orgue.pk, genre="probleme", texte="Cornement au récit")
        s = Signalement.objects.get()
        self.assertEqual((s.auteur, s.etat), (self.ana, "ouvert"))
        self.assertIn("ana Test signale", self.avis(self.gestion)[0])
        self.assertEqual(self.lire("signalement_suivre", s.pk).status_code, 403)
        self.entrer(self.bob)
        self.assertNotContains(self.lire("signalements"), "Cornement")
        self.entrer(self.gestion)
        self.envoyer("signalement_suivre", s.pk, etat="ouvert", notes="")  # rien de changé
        self.assertEqual(self.avis(self.ana), [])
        self.envoyer("signalement_suivre", s.pk, etat="regle", notes="Facteur passé ce matin")
        self.assertIn("(Réglé)", self.avis(self.ana)[0])
        self.entrer(self.ana)
        self.assertContains(self.lire("signalements"), "Facteur passé ce matin")

    def test_entretien_et_echeance(self):
        self.entrer(self.gestion)
        jour = localdate() + timedelta(days=40)
        self.envoyer("orgue_entretien", self.orgue.pk, date="2026-01-10", objet="Accord", prochaine=jour.isoformat())
        self.assertContains(self.lire("orgue", self.orgue.pk), "À prévoir avant le")
        self.entrer(self.ana)
        self.assertNotContains(self.lire("orgue", self.orgue.pk), "Accord")
        self.assertEqual(self.lire("entretien_modifier", Entretien.objects.get().pk).status_code, 403)

        def passer(**champs):
            Instance.objects.update(rappels_le=localdate() - timedelta(days=1), **champs)
            rappeler()
            return len(self.avis(self.gestion))

        self.assertEqual(passer(), 0)  # plus de trente jours
        self.assertEqual(passer(delai_entretien=0), 0)
        self.assertEqual(passer(delai_entretien=40, rappels=False), 1)  # indépendant des rappels du planning
        self.assertEqual(passer(), 1 + 1)
        self.assertEqual(passer(delai_entretien=60), 2)  # entré dans le délai bien avant hier


class FiltresTests(OrguesBase):
    def setUp(self):
        super().setUp()
        self.choeur = Orgue.objects.create(nom="Orgue de chœur", lieu=self.lieu)
        self.ailleurs = Orgue.objects.create(nom="Positif", lieu=Lieu.objects.create(nom="Crypte"), facteur="Dupont")

    def test_occupation(self):
        for o, heure in ((self.orgue, "14"), (self.choeur, "16"), (self.ailleurs, "18")):
            self.reserver(self.gestion, f"{heure}:00", f"{heure}:30", orgue=o.pk)
        self.assertTrue(self.office("09:00"))
        self.entrer(self.gestion)

        def heures(**filtre):
            jours = self.lire("orgues", date=JOUR, **filtre).context["jours"]
            return [localtime(x["debut"]).hour for _, lignes, reste in jours for x in lignes + reste]

        self.assertEqual(heures(), [9, 14, 16, 18])
        self.assertEqual(heures(organ=f"place-{self.lieu.pk}"), [9, 14, 16])
        self.assertEqual(heures(organ=self.choeur.pk), [9, 16])
        self.assertEqual(heures(organ=self.ailleurs.pk), [18])
        self.assertEqual(heures(organ="n'importe quoi"), [9, 14, 16, 18])

    def test_liste_des_orgues_envoie_le_nom_lu_par_les_vues(self):
        self.entrer(self.gestion)
        self.assertContains(self.lire("orgues_demandes"), '<select name="organ"')

    def test_demandes(self):
        self.regler(orgue_direct=False)
        a, b = self.reserver(self.ana), self.reserver(self.ana, orgue=self.ailleurs.pk, date="2100-03-10")
        self.entrer(self.gestion)
        for filtre, attendu in (
            ({}, [a, b]),
            ({"organ": self.ailleurs.pk}, [b]),
            ({"from": "2100-03-09"}, [b]),
            ({"to": "2100-03-09"}, [a]),
            ({"from": "2100-03-08", "to": "2100-03-10"}, [a, b]),
            ({"from": "hier"}, [a, b]),
        ):
            with self.subTest(filtre):
                self.assertEqual(self.lire("orgues_demandes", **filtre).context["demandes"], attendu)

    def test_signalements(self):
        def creer(auteur, orgue, genre, etat):
            return Signalement.objects.create(auteur=auteur, orgue=orgue, genre=genre, etat=etat, texte="x")

        a = creer(self.ana, self.orgue, "probleme", "ouvert")
        b = creer(self.ana, self.ailleurs, "besoin", "regle")
        c = creer(self.bob, self.ailleurs, "besoin", "cours")
        Orgue.objects.filter(pk=self.ailleurs.pk).update(archive=True)

        def vus(**filtre):
            contexte = self.lire("signalements", **filtre).context
            return {*contexte["suivis"], *contexte["page"]}

        self.entrer(self.gestion)
        self.assertEqual(vus(), {a, b, c})
        self.assertEqual(vus(organ=self.ailleurs.pk), {b, c})
        self.assertEqual(vus(kind="need", status="resolved"), {b})
        self.assertEqual(vus(status="inconnu"), {a, b, c})
        self.entrer(self.ana)
        self.assertEqual(vus(), {a, b})  # un orgue archivé n'efface pas ses signalements
        self.assertEqual(vus(kind="need"), {b})  # jamais ceux des autres

    def test_fiches(self):
        self.entrer(self.ana)
        for filtre, attendu in (
            ({}, [self.orgue, self.choeur, self.ailleurs]),
            ({"q": "dupont"}, [self.ailleurs]),
            ({"q": "église chœur"}, [self.choeur]),
            ({"place": self.lieu.pk}, [self.orgue, self.choeur]),
            ({"place": "x"}, [self.orgue, self.choeur, self.ailleurs]),
        ):
            with self.subTest(filtre):
                self.assertCountEqual(self.lire("orgues_fiches", **filtre).context["orgues"], attendu)


class ExterieurTests(OrguesBase):
    def test_fiche_anonymisee_hors_du_choix_sauf_sur_ses_creneaux(self):
        paul = Exterieur.objects.create(nom="Paul")
        r = self.reserver(self.gestion, exterieur=paul.pk)
        anonymiser(paul)
        self.assertNotIn(paul, self.lire("reservation_creer").context["form"].fields["exterieur"].queryset)
        self.assertIn(paul, self.lire("reservation_modifier", r.pk).context["form"].fields["exterieur"].queryset)

    def test_ses_creneaux_seulement(self):
        Orgue.objects.update(consignes="Clé à la sacristie")
        paul, jean = Exterieur.objects.create(nom="Paul"), Exterieur.objects.create(nom="Jean")
        self.reserver(self.gestion, "14:00", "15:00", exterieur=paul.pk, note="À surveiller")
        self.reserver(self.gestion, "16:00", "17:00", exterieur=jean.pk)
        self.client.logout()
        page = self.client.get(reverse("acces", args=[creer(Lien.Nature.EXTERIEUR, exterieur=paul)]))
        self.assertContains(page, "14:00 – 15:00")
        self.assertContains(page, "Clé à la sacristie")
        self.assertNotContains(page, "16:00 – 17:00")
        self.assertNotContains(page, "À surveiller")


class PubliqueTests(OrguesBase):
    """Page publique de signalement : l'inconnu ne choisit rien, et ne voit le nom de personne."""

    def setUp(self):
        super().setUp()
        Orgue.objects.update(jeton_public="code-secret")
        self.public = Client()
        self.adresse = reverse("signaler_lien", args=["code-secret"])

    def envoi(self, **champs):
        return self.public.post(self.adresse, {"genre": "probleme", "texte": "Cornement", "accord": "on"} | champs)

    def en_cours(self, decalage=0, **champs):
        """Réservation de Ana d'une heure, centrée sur maintenant (décalée de `decalage` minutes)."""
        milieu = now() + timedelta(minutes=decalage)
        champs = {"personne": self.ana, "acceptee": True} | champs
        return Reservation.objects.create(orgue=self.orgue, debut=milieu - timedelta(minutes=30), fin=milieu + timedelta(minutes=30), **champs)

    def test_accord_date(self):
        self.assertEqual(self.envoi().status_code, 302)
        s = Signalement.objects.get()
        self.assertIsNotNone(s.accord_le)
        self.entrer(self.gestion)
        self.assertContains(self.lire("signalement_suivre", s.pk), "Accord sur les données donné le")

    def test_jeton_faux_vide_ou_orgue_archive(self):
        for adresse in (reverse("signaler_lien", args=["faux"]), self.adresse):
            Orgue.objects.update(jeton_public="" if adresse == self.adresse else "code-secret")
            self.assertEqual(self.public.get(adresse).status_code, 404)
        Orgue.objects.update(jeton_public="code-secret", archive=True)
        self.assertEqual(self.public.get(self.adresse).status_code, 404)
        self.assertEqual(self.envoi().status_code, 404)
        self.assertFalse(Signalement.objects.exists())

    def test_envoi_sans_compte(self):
        autre = Orgue.objects.create(nom="Orgue de chœur", lieu=self.lieu)
        page = self.public.get(self.adresse)
        self.assertEqual(page["X-Robots-Tag"], "noindex")
        self.assertNotContains(page, "photos")
        reponse = self.envoi(nom="Une passante", orgue=autre.pk, auteur=self.ana.pk, photos=SimpleUploadedFile("x.jpg", b"pas une image"))
        self.assertRedirects(reponse, self.adresse + "?thanks=1")
        s = Signalement.objects.get()
        self.assertEqual((s.orgue, s.auteur, s.nom, s.reservation), (self.orgue, None, "Une passante", None))
        self.assertFalse(Photo.objects.exists())
        self.assertIn("page publique", self.avis(self.gestion)[0])
        self.assertContains(self.public.get(self.adresse + "?thanks=1"), "Merci")

    def test_initiales_seulement_et_reservation_declaree(self):
        r = self.en_cours(note="Secret", contact="0600000000")
        page = self.public.get(self.adresse)
        self.assertContains(page, "(A. T.)")
        for interdit in ("ana Test", "Secret", "0600000000"):
            self.assertNotContains(page, interdit)
        self.envoi(reservation=r.pk)
        s = Signalement.objects.get()
        self.assertEqual((s.auteur, s.reservation), (None, r))
        self.entrer(self.gestion)
        liste = self.lire("signalements")
        self.assertContains(liste, "Page publique")
        self.assertContains(liste, "ana Test")
        self.assertContains(liste, "non vérifié")
        self.assertContains(self.lire("signalement_suivre", s.pk), "non vérifié")
        self.envoyer("signalement_suivre", s.pk, etat="regle", notes="")  # personne à prévenir
        self.assertEqual(self.avis(self.ana), [])

    def test_reservation_hors_creneau_ou_d_un_autre_orgue_refusee(self):
        autre = Orgue.objects.create(nom="Orgue de chœur", lieu=self.lieu)
        ailleurs = Reservation.objects.create(orgue=autre, debut=now() - timedelta(minutes=10), fin=now() + timedelta(minutes=10), personne=self.ana, acceptee=True)
        loin = self.en_cours(decalage=180)
        passee = self.en_cours(decalage=-180)
        attente = Reservation.objects.create(orgue=self.orgue, debut=now(), fin=now() + timedelta(minutes=30), personne=self.bob)
        annulee = self.en_cours(annulee=True)
        page = self.public.get(self.adresse)
        self.assertNotContains(page, "Êtes-vous")
        for r in (ailleurs, loin, passee, attente, annulee):
            with self.subTest(r.pk):
                self.assertEqual(self.envoi(reservation=r.pk).status_code, 200)
        self.assertFalse(Signalement.objects.exists())
        proche = self.en_cours(decalage=40)  # commence dans 10 minutes
        self.assertContains(self.public.get(self.adresse), "Êtes-vous")
        self.envoi(reservation=proche.pk)
        self.assertEqual(Signalement.objects.get().reservation, proche)

    def test_trois_par_heure_et_par_orgue(self):
        for _n in range(3):
            Signalement.objects.create(orgue=self.orgue, texte="x")
        ancien = Signalement.objects.create(orgue=self.orgue, texte="ancien")
        Signalement.objects.filter(pk=ancien.pk).update(date=now() - timedelta(hours=2))
        self.assertContains(self.envoi(), "Trop de signalements")
        self.assertEqual(Signalement.objects.count(), 4)
        Signalement.objects.filter(orgue=self.orgue, texte="x").first().delete()
        self.assertEqual(self.envoi().status_code, 302)
        self.assertEqual(Signalement.objects.count(), 4)

    def test_supprimer_un_envoi_public_seulement(self):
        public = Signalement.objects.create(orgue=self.orgue, texte="injure")
        interne = Signalement.objects.create(orgue=self.orgue, texte="x", auteur=self.gestion)
        self.entrer(self.gestion)
        self.assertEqual(self.envoyer("signalement_supprimer", interne.pk).status_code, 404)
        self.envoyer("signalement_supprimer", public.pk)
        self.assertEqual(Signalement.objects.get(), interne)

    def test_jeton_absent_du_journal_des_erreurs(self):
        self.public.raise_request_exception = False
        with mock.patch("orgues.publiques.proposables", side_effect=ValueError), self.assertLogs("django.request"):
            self.assertEqual(self.public.get(self.adresse).status_code, 500)
        ligne = Journal.objects.get(action="Erreur de l'application")
        self.assertIn("report", ligne.cible)
        self.assertNotIn(Orgue.objects.get(pk=self.orgue.pk).jeton_public, ligne.cible)
        self.assertEqual(self.public.get("/organs/report/%00/").status_code, 404)

    def test_affiche_et_code(self):
        self.entrer(self.gestion)
        Orgue.objects.update(jeton_public="")
        self.assertContains(self.lire("orgue_affiche", self.orgue.pk), "Activer la page publique")
        self.envoyer("orgue_affiche", self.orgue.pk, action="activer")
        ancien = Orgue.objects.get().jeton_public
        page = self.lire("orgue_affiche", self.orgue.pk)
        self.assertContains(page, "<svg")
        self.assertContains(page, "/organs/report/" + ancien + "/")
        self.assertContains(page, "cessera de fonctionner")
        pdf = self.client.get(reverse("orgue_affiche", args=[self.orgue.pk]) + "?pdf")
        [feuille] = PdfReader(BytesIO(b"".join(pdf.streaming_content))).pages
        self.assertIn(self.orgue.nom, feuille.extract_text())
        self.assertIn(ancien, feuille.extract_text())
        self.assertEqual(self.public.get(reverse("signaler_lien", args=[ancien])).status_code, 200)
        self.envoyer("orgue_affiche", self.orgue.pk, action="changer")
        nouveau = Orgue.objects.get().jeton_public
        self.assertNotEqual(ancien, nouveau)
        self.assertEqual(self.public.get(reverse("signaler_lien", args=[ancien])).status_code, 404)
        self.assertEqual(self.public.get(reverse("signaler_lien", args=[nouveau])).status_code, 200)
        self.assertFalse(any(nouveau in f"{j.cible}{j.detail}" for j in Journal.objects.all()))
        self.envoyer("orgue_affiche", self.orgue.pk, action="desactiver")
        self.assertEqual(Orgue.objects.get().jeton_public, "")
        self.assertEqual(self.public.get(reverse("signaler_lien", args=[nouveau])).status_code, 404)

    def test_affiche_reservee_a_la_gestion(self):
        adresse = reverse("orgue_affiche", args=[self.orgue.pk])
        self.entrer(self.ana)
        self.assertEqual(self.client.get(adresse).status_code, 403)
        self.assertEqual(self.client.post(adresse, {"action": "changer"}).status_code, 403)
        self.assertEqual(Orgue.objects.get().jeton_public, "code-secret")
        self.assertNotContains(self.lire("orgue", self.orgue.pk), "Affiche pour la tribune")
        self.assertEqual(self.public.get(adresse).status_code, 302)  # connexion demandée
        self.entrer(self.gestion)
        self.assertContains(self.lire("orgue", self.orgue.pk), "Affiche pour la tribune")


def mail_outbox():
    return mail.outbox


def textes(page):
    """Messages affichés : le texte de la page contient déjà « À prévenir vous-même » (fenêtre de confirmation)."""
    return [str(m) for m in page.context["messages"]]


def heure(h, m=0):
    return make_aware(datetime.fromisoformat(f"{JOUR}T{h:02d}:{m:02d}"))


class DemandePubliqueTests(OrguesBase):
    def setUp(self):
        super().setUp()
        self.regler(orgue_public=True)
        self.public = Client()
        self.adresse = reverse("demander_orgue")
        self.pele = Usage.objects.get_or_create(nom="Mariage", defaults={"ordre": 1})[0]

    def demander(self, de="14:00", a="17:00", **champs):
        donnees = {"orgue": self.orgue.pk, "date": (localdate() + timedelta(days=30)).isoformat(), "de": de, "a": a}
        donnees |= {"accord": "on", "pour": self.pele.pk, "groupe": "Paroisse Saint-Jean", "email": "jean@exemple.org", "contact": "0600000000"} | champs
        return self.public.post(self.adresse, donnees)

    def traiter(self, r, **champs):
        self.entrer(self.gestion)
        return self.envoyer("reservation_traiter", r.pk, **champs)

    def test_accord_obligatoire_sauf_reglage(self):
        self.assertContains(self.public.get(self.adresse), reverse("page_donnees"))
        self.assertEqual(self.demander(accord="").status_code, 200)
        self.assertFalse(Reservation.objects.exists())
        self.regler(accord_public=False)
        self.assertNotIn("accord", self.public.get(self.adresse).context["form"].fields)
        self.assertEqual(self.demander(accord="").status_code, 302)
        self.assertIsNone(Reservation.objects.get().accord_le)

    def test_accord_date_visible_et_exporte(self):
        self.assertEqual(self.demander().status_code, 302)
        r = Reservation.objects.get()
        self.assertIsNotNone(r.accord_le)
        self.entrer(self.gestion)
        self.assertContains(self.lire("orgues_demandes"), "accord donné le")
        self.assertContains(self.lire("reservation", r.pk), "Accord sur les données")
        Reservation.objects.update(personne=self.gestion, groupe="")
        self.assertIn(r.accord_le.isoformat(), exporter(self.gestion))

    def test_fermee_au_depart(self):
        self.regler(orgue_public=False)
        self.assertEqual(self.public.get(self.adresse).status_code, 404)
        self.assertEqual(self.demander().status_code, 404)
        self.assertFalse(Reservation.objects.exists())
        self.entrer(self.gestion)
        self.assertNotContains(self.lire("orgues_demandes"), self.adresse)

    def test_toujours_a_valider_sans_titulaire_force(self):
        self.regler(orgue_direct=True, orgue_direct_exterieurs=True)
        page = self.public.get(self.adresse)
        self.assertEqual(page["X-Robots-Tag"], "noindex")
        self.assertNotContains(page, "ana Test")
        paul = Exterieur.objects.create(nom="Paul")
        self.assertRedirects(self.demander(personne=self.ana.pk, exterieur=paul.pk, acceptee="on"), self.adresse + "?thanks=1")
        r = Reservation.objects.get()
        self.assertEqual((r.groupe, r.contact, r.email, r.personne, r.exterieur, r.acceptee, r.publique), ("Paroisse Saint-Jean", "0600000000", "jean@exemple.org", None, None, False, True))
        avis = self.avis(self.gestion)[0]
        self.assertIn("Demande d'orgue par le formulaire public", avis)
        self.assertNotIn("Paroisse Saint-Jean", avis)
        self.entrer(self.gestion)
        page = self.lire("orgues_demandes")
        self.assertContains(page, self.adresse)
        self.assertContains(page, "0600000000")
        self.assertContains(page, "mailto:jean@exemple.org")

    def test_email_obligatoire_telephone_facultatif(self):
        for email in ("", "pas-une-adresse"):
            self.assertEqual(self.demander(email=email).status_code, 200)
        self.assertFalse(Reservation.objects.exists())
        self.assertEqual(self.demander(contact="").status_code, 302)
        self.assertEqual(Reservation.objects.get().contact, "")

    def test_autre_exige_un_motif(self):
        self.assertContains(self.demander(pour="autre", motif=" "), "Précisez l")
        self.assertFalse(Reservation.objects.exists())
        self.demander(pour="autre", motif="Concert")
        self.demander(pour=self.pele.pk, motif="ignoré", de="18:00", a="19:00")
        concert, pele = Reservation.objects.order_by("debut")
        self.assertEqual((concert.nature, concert.motif, concert.usage), ("autre", "Concert", "Concert"))
        self.assertEqual((pele.nature, pele.motif, pele.usage), ("autre", "Mariage", "Mariage"))

    def test_liste_des_utilisations(self):
        Usage.objects.create(nom="Concert")
        page = self.public.get(self.adresse)
        self.assertEqual([c[1] for c in page.context["form"].fields["pour"].choices], ["Mariage", "Concert", "Autre"])
        self.assertNotContains(page, "Travail ou répétition")
        self.demander(pour=Usage.objects.get(nom="Concert").pk)
        Usage.objects.get(nom="Concert").delete()  # la demande a recopié le nom
        r = Reservation.objects.get()
        self.assertEqual((r.nature, r.motif), ("autre", "Concert"))
        self.assertEqual(self.demander(pour="travail").status_code, 200)  # plus rien d'autre que la liste
        Usage.objects.all().delete()
        self.assertEqual([c[0] for c in self.public.get(self.adresse).context["form"].fields["pour"].choices], ["autre"])

    @avec_mail()
    def test_accuse_sans_texte_de_l_inconnu(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.demander(groupe="Chorale <b>Pirate</b>", note="Écrivez à tiers@exemple.org", pour="autre", motif="Visitez evil.example")
        [mail] = mail_outbox()
        self.assertEqual(mail.to, ["jean@exemple.org"])
        contenu = mail.subject + mail.body + "".join(str(a[0]) for a in getattr(mail, "alternatives", []))
        for interdit in ("Pirate", "tiers@exemple.org", "evil.example"):
            self.assertNotIn(interdit, contenu)
        self.assertIn("Autre", contenu)

    @avec_mail()
    def test_e_mails_dans_la_langue_du_demandeur(self):
        self.public.defaults["HTTP_ACCEPT_LANGUAGE"] = "de"
        with self.captureOnCommitCallbacks(execute=True):
            self.demander()
        r = Reservation.objects.get()
        self.assertEqual(r.langue, "de")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("reservation_traiter", args=[r.pk]), {"accepte": "1"})
        accuse, reponse = mail_outbox()
        for mail in (accuse, reponse):
            self.assertIn('<html lang="de"', str(mail.alternatives[0][0]))

    @avec_mail()
    def test_accuse_seulement_une_fois_enregistree(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.demander(email="faux")
        self.assertEqual(mail_outbox(), [])

    def test_trois_en_attente_au_plus_par_adresse(self):
        for h in (8, 9, 10):
            self.assertEqual(self.demander(f"{h}:00", f"{h}:30").status_code, 302)
        autre_orgue = Orgue.objects.create(nom="Orgue de chœur", lieu=self.lieu)
        self.assertContains(self.demander("12:00", "13:00", orgue=autre_orgue.pk, email="JEAN@exemple.org"), "Trois demandes")
        self.assertEqual(self.demander("12:00", "13:00", email="autre@exemple.org").status_code, 302)
        self.traiter(Reservation.objects.order_by("debut").first(), accepte="0")  # une réponse libère une place
        self.assertEqual(self.demander("14:00", "15:00").status_code, 302)

    def test_reponse_a_transmettre(self):
        self.demander()
        self.demander("18:00", "19:00")
        r, refusee = Reservation.objects.order_by("debut")
        page = self.traiter(r, accepte="1", de="15:00", a="16:00")
        [rappel] = [t for t in textes(page) if "À prévenir vous-même" in t]
        for attendu in ("Paroisse Saint-Jean", "jean@exemple.org", "0600000000", "horaires réduits", "L'e-mail n'est pas parti"):
            self.assertIn(attendu, rappel)
        self.assertEqual([m.extra_tags for m in page.context["messages"]], ["fenetre"])
        self.assertIn("À prévenir vous-même", textes(self.envoyer("reservation_traiter", refusee.pk, accepte="0", motif="Complet"))[0])
        r.refresh_from_db()
        refusee.refresh_from_db()
        self.assertEqual((r.acceptee, localtime(r.debut).hour, localtime(r.fin).hour), (True, 15, 16))
        self.assertTrue(r.traitee_le and refusee.traitee_le)
        self.assertEqual((refusee.refusee, refusee.suivi), (True, "Complet"))  # la ligne reste

    def test_telephone_seul_sans_email(self):
        self.demander()
        r = Reservation.objects.get()
        Reservation.objects.update(email="")
        with avec_mail():
            page = self.traiter(r, accepte="1")
        rappel = textes(page)[0]
        self.assertIn("0600000000", rappel)
        self.assertNotIn("n'est pas parti", rappel)
        self.assertEqual(mail_outbox(), [])

    @avec_mail()
    def test_reponses_par_email_sans_rappel(self):
        self.orgue.consignes = "Clé chez le sacristain"
        self.orgue.save()
        for h in (8, 10, 12):
            self.demander(f"{h}:00", f"{h + 1}:00")
        for r, reponse in zip(Reservation.objects.order_by("debut"), ({"accepte": "1"}, {"accepte": "1", "de": "10:00", "a": "10:30", "motif": "Messe"}, {"accepte": "0", "motif": "Complet"})):
            page = self.traiter(r, **reponse)
            self.assertEqual(textes(page), ["Réponse envoyée par e-mail à jean@exemple.org."])
        accord, reduite, refus = mail_outbox()
        self.assertIn("Clé chez le sacristain", accord.body)
        self.assertIn("Messe", reduite.body)
        self.assertIn("Complet", refus.body)
        self.assertNotIn("Clé chez le sacristain", refus.body)

    @avec_mail()
    def test_refus_sans_texte_de_l_inconnu(self):
        self.demander(pour="autre", motif="Visitez evil.example")
        self.traiter(Reservation.objects.get(), accepte="0")
        [refus] = mail_outbox()
        self.assertNotIn("evil.example", refus.body)
        self.assertIn("Objet : Autre", refus.body)

    def test_creneaux_tout_juste_passes_comptent_encore(self):
        for h in (8, 9, 10):
            self.demander(f"{h}:00", f"{h}:30")
        Reservation.objects.update(debut=now() - timedelta(minutes=5), fin=now() - timedelta(minutes=4))
        self.assertContains(self.demander(), "Trois demandes")

    @avec_mail()
    def test_echec_d_envoi_rappelle_le_contact(self):
        self.demander()
        with mock.patch("orgues.views.envoyer", return_value=False):
            page = self.traiter(Reservation.objects.get(), accepte="1")
        [rappel] = textes(page)
        self.assertIn("jean@exemple.org", rappel)
        self.assertIn("L'e-mail n'est pas parti", rappel)

    @avec_mail()
    def test_deplacement_et_annulation_par_la_gestion(self):
        self.demander()
        r = Reservation.objects.get()
        self.traiter(r, accepte="1")
        mail_outbox().clear()
        self.assertEqual(self.lire("reservation_annuler", r.pk).status_code, 200)  # confirmation : rien ne part
        self.assertEqual(mail_outbox(), [])
        donnees = {"orgue": self.orgue.pk, "date": localdate(r.debut), "de": "10:00", "a": "11:00", "nature": "travail", "groupe": r.groupe, "contact": r.contact, "email": r.email}
        page = self.envoyer("reservation_modifier", r.pk, **donnees)
        self.assertEqual([m for m in textes(page) if "Réponse envoyée" in m], ["Réponse envoyée par e-mail à jean@exemple.org."])
        r.refresh_from_db()
        self.assertEqual(localtime(r.debut).hour, 10)
        self.assertEqual(len(mail_outbox()), 1)
        page = self.envoyer("reservation_annuler", r.pk)
        self.assertIn("Réponse envoyée", textes(page)[0])
        self.assertEqual(len(mail_outbox()), 2)
        self.assertFalse(Reservation.objects.exists())

    def test_deplacement_en_attente_et_annulation_sans_email(self):
        self.demander()
        r = Reservation.objects.get()
        self.entrer(self.gestion)
        donnees = {"orgue": self.orgue.pk, "date": localdate(r.debut), "de": "10:00", "a": "11:00", "nature": "travail", "groupe": r.groupe, "contact": r.contact, "email": r.email}
        with avec_mail():
            page = self.envoyer("reservation_modifier", r.pk, **donnees)
        self.assertEqual(mail_outbox(), [])  # en attente : un e-mail laisserait croire à un accord
        self.assertTrue(any("À prévenir vous-même" in t and "0600000000" in t for t in textes(page)))
        page = self.envoyer("reservation_annuler", r.pk)
        rappel = textes(page)[0]
        self.assertTrue("jean@exemple.org" in rappel and "0600000000" in rappel and "annulée" in rappel)
        self.assertFalse(Reservation.objects.exists())

    def test_saisies_refusees(self):
        archive = Orgue.objects.create(nom="Ancien", lieu=self.lieu, archive=True)
        for champs in ({"groupe": " "}, {"nature": "entretien", "pour": "entretien"}, {"orgue": archive.pk}, {"date": "9999-12-31"}, {"date": "2020-01-01"}, {"a": "13:00"}):
            with self.subTest(champs):
                self.assertEqual(self.demander(**champs).status_code, 200)
        self.assertFalse(Reservation.objects.exists())

    def test_creneau_pris_sans_nom(self):
        self.reserver(self.ana, date=(localdate() + timedelta(days=30)).isoformat(), note="Privée")
        page = self.demander()
        self.assertContains(page, "L&#x27;orgue est déjà pris : depuis 14:00, jusqu&#x27;à 15:00")
        for interdit in ("ana Test", "Privée", "réservé"):
            self.assertNotContains(page, interdit)

    def test_vingt_en_attente_au_plus(self):
        for n in range(20):
            self.demander(email=f"g{n}@exemple.org")
        self.assertContains(self.demander(email="dernier@exemple.org"), "Trop de demandes")
        self.assertEqual(Reservation.objects.count(), 20)

    def test_contact_de_l_instance(self):
        self.regler(orgue_contact="orgues@exemple.org", orgue_contact_public=False)
        self.assertNotContains(self.public.get(self.adresse), "orgues@exemple.org")
        self.regler(orgue_contact_public=True)
        self.assertContains(self.public.get(self.adresse), "mailto:orgues@exemple.org")

    def test_merci_selon_l_envoi_d_emails(self):
        self.assertContains(self.public.get(self.adresse + "?thanks=1"), "par téléphone")
        with avec_mail():
            self.assertContains(self.public.get(self.adresse + "?thanks=1"), "accusé de réception")

    def test_demandes_traitees_retrouvees(self):
        self.demander("08:00", "09:00")
        self.demander("10:00", "11:00", groupe="Refusés")
        passee = Reservation.objects.create(orgue=self.orgue, debut=now() - timedelta(days=2), fin=now() - timedelta(days=2) + timedelta(hours=1), groupe="Oublié", contact="01")
        self.regler(orgue_direct=True)
        self.reserver(self.ana, "12:00", "13:00", date=(localdate() + timedelta(days=40)).isoformat())  # directe : pas une demande
        self.regler(orgue_direct=False)
        en_attente = self.reserver(self.bob, "9:00", "10:00", date=(localdate() + timedelta(days=41)).isoformat())
        premiere, seconde = Reservation.objects.filter(publique=True).order_by("debut")
        self.traiter(premiere, accepte="1")
        self.traiter(seconde, accepte="0", motif="Complet")
        self.envoyer("reservation_traiter", en_attente.pk, accepte="0", motif="Non")
        publique, internes = self.lire("orgues_demandes").context["traitees"]
        self.assertEqual((publique[1], internes[1]), (2, 2))
        self.assertEqual({r.pk for r in publique[2]}, {premiere.pk, seconde.pk})
        self.assertEqual({r.pk for r in internes[2]}, {passee.pk, en_attente.pk})
        page = self.lire("orgues_demandes")
        self.assertContains(page, "Traitées : formulaire public (2)")
        self.assertContains(page, "Traitées : utilisateurs et extérieurs (2)")
        self.assertContains(page, "Complet")
        self.assertNotContains(page, "<details class=\"carte\" open")
        self.assertContains(self.lire("orgues_demandes", **{"from": "2000-01-01"}), "<details class=\"carte\" open")
        self.assertEqual(self.lire("orgues_demandes").context["demandes"], [])

    def test_refusee_absente_de_mes_reservations(self):
        self.regler(orgue_direct=False)
        r = self.reserver(self.ana)
        self.traiter(r, accepte="0")
        self.assertTrue(Reservation.objects.get().refusee)
        self.entrer(self.ana)
        self.assertEqual(self.lire("orgues").context["miennes"], [])
        self.assertEqual(self.lire("reservation", r.pk).status_code, 404)
        self.ana.delete()  # une demande refusée ne retient pas le compte
        self.assertFalse(Reservation.objects.exists())


class OrgueDejaPrisTests(OrguesBase):
    def vague(self, *genes):
        r = Reservation(orgue=self.orgue, debut=heure(10), fin=heure(12))
        return vaguement([(heure(*d), heure(*f), "x") for d, f in genes], r)

    def test_cas(self):
        self.assertEqual(self.vague(((9, 40), (11, 0))), ["depuis 09:40"])
        self.assertEqual(self.vague(((11, 0), (12, 30))), ["jusqu'à 12:30"])
        self.assertEqual(self.vague(((9, 0), (13, 0))), ["depuis 09:00, jusqu'à 13:00"])
        self.assertEqual(self.vague(((10, 30), (11, 0))), ["depuis 10:30, jusqu'à 11:00"])
        self.assertEqual(self.vague(((10, 0), (12, 0))), ["depuis 10:00, jusqu'à 12:00"])

    def test_occupations_enchainees_et_separees(self):
        self.assertEqual(self.vague(((9, 40), (11, 0)), ((10, 55), (12, 15))), ["depuis 09:40, jusqu'à 12:15"])
        self.assertEqual(self.vague(((9, 40), (11, 0)), ((11, 0), (12, 15))), ["depuis 09:40, jusqu'à 12:15"])  # elles se touchent
        self.assertEqual(self.vague(((10, 0), (10, 30)), ((11, 30), (12, 30))), ["depuis 10:00, jusqu'à 10:30", "jusqu'à 12:30"])

    def test_connecte_voit_le_detail(self):
        self.reserver(self.ana, "09:40", "11:00")
        self.reserver(self.bob, "11:00", "12:15")
        self.assertIsNone(self.reserver(self.ana, "10:00", "12:00"))
        self.assertContains(self.page, "09:40 – 11:00 (réservé)")


class UsagesTests(OrguesBase):
    def setUp(self):
        super().setUp()
        Usage.objects.create(nom="Mariage", ordre=1)
        self.admin = self.compte("tech@exemple.org", modele="Administrateur technique")

    def test_droit(self):
        for qui in (self.ana, self.gestion):
            self.entrer(qui)
            self.assertEqual(self.lire("usages").status_code, 403)
            self.assertEqual(self.client.post(reverse("usage_creer"), {"nom": "X"}).status_code, 403)
        self.assertFalse(Usage.objects.filter(nom="X").exists())
        self.entrer(self.admin)
        self.assertContains(self.lire("usages"), "Mariage")

    def test_ajouter_renommer_ranger_supprimer(self):
        self.entrer(self.admin)
        self.envoyer("usage_creer", nom="Concert")
        self.envoyer("usage_creer", nom="Concert")  # nom déjà pris
        concert, pele = Usage.objects.get(nom="Concert"), Usage.objects.get(nom="Mariage")
        self.assertEqual(list(Usage.objects.values_list("nom", flat=True)), ["Mariage", "Concert"])
        self.envoyer("usage_modifier", concert.pk, nom="Récital")
        self.envoyer("usages_ranger", ordre=[concert.pk, pele.pk])
        self.assertEqual(list(Usage.objects.values_list("nom", flat=True)), ["Récital", "Mariage"])
        self.envoyer("usage_supprimer", pele.pk)
        self.assertEqual(list(Usage.objects.values_list("nom", flat=True)), ["Récital"])


class NaturesRetireesTests(OrguesBase):
    def test_ancienne_nature_devient_autre(self):
        debut = timezone.now()
        r = Reservation.objects.create(orgue=self.orgue, debut=debut, fin=debut + timedelta(hours=1), nature="ancienne")
        import_module("orgues.migrations.0017_natures").reclasser(apps, None)
        r.refresh_from_db()
        self.assertEqual((r.nature, r.motif), ("autre", "Ancienne"))


class AfficheContactTests(OrguesBase):
    def pages(self):
        Orgue.objects.update(jeton_public="code-secret")
        self.entrer(self.gestion)
        pdf = self.client.get(reverse("orgue_affiche", args=[self.orgue.pk]) + "?pdf")
        return PdfReader(BytesIO(b"".join(pdf.streaming_content))).pages

    def test_contact_sur_une_page(self):
        self.assertNotIn("Contact", self.pages()[0].extract_text())
        self.regler(orgue_contact="orgues@exemple.org", orgue_contact_affiche=False)
        self.assertNotIn("orgues@exemple.org", self.pages()[0].extract_text())
        self.regler(orgue_contact_affiche=True)
        Orgue.objects.update(nom="Grand orgue de la tribune de l’église Saint-Jean, nef et chœur")
        [feuille] = self.pages()
        self.assertIn("Contact : orgues@exemple.org", feuille.extract_text())


class ExterieurReserveTests(OrguesBase):
    def setUp(self):
        super().setUp()
        self.paul = Exterieur.objects.create(nom="Paul", peut_reserver_orgue=True)
        self.jean = Exterieur.objects.create(nom="Jean", peut_reserver_orgue=True)
        self.public = Client()
        self.jeton = creer(Lien.Nature.EXTERIEUR, now() + timedelta(days=5), exterieur=self.paul)
        self.reserver_url = reverse("reserver_orgue_lien", args=[self.jeton])
        self.annuler_url = reverse("annuler_orgue_lien", args=[self.jeton])

    def demander(self, de="14:00", a="15:00", **champs):
        donnees = {"orgue": self.orgue.pk, "date": JOUR, "de": de, "a": a, "nature": "travail"} | champs
        return self.public.post(self.reserver_url, donnees)

    def futur(self, qui, jour=JOUR, de=14, **champs):
        debut = make_aware(datetime.fromisoformat(f"{jour}T{de:02d}:00"))
        return Reservation.objects.create(orgue=self.orgue, debut=debut, fin=debut + timedelta(hours=1), exterieur=qui, **champs)

    def test_sans_la_case_ou_sans_lien_valable(self):
        self.assertEqual(self.public.get(self.reserver_url).status_code, 200)
        self.assertContains(self.public.get(reverse("acces", args=[self.jeton])), "Réserver un orgue")
        Exterieur.objects.filter(pk=self.paul.pk).update(peut_reserver_orgue=False)
        autre = self.futur(self.paul)
        self.assertNotContains(self.public.get(reverse("acces", args=[self.jeton])), "Réserver un orgue")
        for reponse in (
            self.public.get(self.reserver_url),
            self.demander(),
            self.public.post(self.annuler_url, {"reservation": autre.pk}),
        ):
            self.assertEqual(reponse.status_code, 404)
        self.assertEqual(Reservation.objects.count(), 1)

    def test_reservation_d_un_autre_lieu_tue_a_l_exterieur(self):
        crypte = Lieu.objects.create(nom="Crypte")
        self.lieu.occupe_aussi.add(crypte)
        self.regler(orgue_direct_exterieurs=True)
        self.assertTrue(self.reserver(self.ana, orgue=Orgue.objects.create(nom="Positif", lieu=crypte).pk))
        reponse = self.demander()
        textes = [str(m) for m in reponse.wsgi_request._messages]
        self.assertTrue(textes)
        self.assertFalse([t for t in textes if "déjà réservé" in t])
        self.assertTrue(Reservation.objects.filter(exterieur=self.paul, acceptee=True).exists())

    def test_lien_expire_ou_revoque(self):
        Lien.objects.update(expire=now() - timedelta(minutes=1))
        self.assertEqual(self.demander().status_code, 404)
        Lien.objects.update(expire=now() + timedelta(days=1))
        self.assertEqual(self.public.get(self.reserver_url).status_code, 200)
        Lien.objects.all().delete()
        self.assertEqual(self.public.get(self.reserver_url).status_code, 404)
        self.assertEqual(self.public.post(self.annuler_url, {"reservation": 1}).status_code, 404)
        self.assertEqual(self.public.get(reverse("reserver_orgue_lien", args=["faux"])).status_code, 404)

    def test_direct_ou_a_valider_selon_le_reglage(self):
        self.regler(orgue_direct_exterieurs=True)
        self.assertEqual(self.demander().status_code, 302)
        r = Reservation.objects.get()
        self.assertEqual((r.exterieur, r.personne, r.acceptee), (self.paul, None, True))
        self.regler(orgue_direct_exterieurs=False)
        self.assertEqual(self.demander("16:00", "17:00").status_code, 302)
        attente = Reservation.objects.get(acceptee=False)
        self.assertEqual(attente.exterieur, self.paul)
        self.assertIn("Paul demande un orgue", self.avis(self.gestion)[0])
        self.assertContains(self.public.get(reverse("acces", args=[self.jeton])), "En attente de réponse")
        # la gestion répond : elle accepte, ou refuse, sans erreur pour un titulaire extérieur
        self.entrer(self.gestion)
        self.envoyer("reservation_traiter", attente.pk, accepte="1")
        attente.refresh_from_db()
        self.assertTrue(attente.acceptee)
        self.demander("18:00", "19:00")
        refusee = Reservation.objects.get(acceptee=False)
        self.envoyer("reservation_traiter", refusee.pk, accepte="0", motif="Pas ce soir")
        page = self.public.get(reverse("acces", args=[self.jeton]))
        self.assertContains(page, "Refusée")
        self.assertContains(page, "Motif du refus : Pas ce soir")
        self.assertNotContains(page, "En attente de réponse")
        # refusée, elle n'occupe rien, ne se traite plus, ne s'annule pas et n'empêche aucune suppression
        self.assertEqual(self.lire("orgues_demandes").context["demandes"], [])
        self.envoyer("reservation_traiter", refusee.pk, accepte="1")
        self.public.post(self.annuler_url, {"reservation": refusee.pk})
        refusee.refresh_from_db()
        self.assertEqual((refusee.acceptee, refusee.refusee), (False, True))
        self.assertEqual(self.demander("18:00", "19:00").status_code, 302)
        with self.assertRaises(ProtectedError):
            self.paul.delete()
        Reservation.objects.filter(refusee=False).delete()
        Exterieur.objects.get(pk=self.paul.pk).delete()
        self.assertFalse(Reservation.objects.exists())
        attente = self.futur(self.jean, acceptee=True)
        self.assertContains(self.lire("reservation", attente.pk), "Jean")

    def test_accepter_en_reduisant_les_heures(self):
        self.demander("14:00", "17:00")
        r = Reservation.objects.get()
        self.entrer(self.gestion)
        self.assertContains(self.lire("orgues_demandes"), 'name="de" required value="14:00"')
        for de, a in (("13:59", "16:00"), ("15:00", "17:01"), ("16:00", "15:00"), ("15:00", "15:00"), ("x", "16:00")):
            with self.subTest(de=de, a=a):
                self.assertContains(self.envoyer("reservation_traiter", r.pk, accepte="1", de=de, a=a), "Horaires refusés")
                r.refresh_from_db()
                self.assertFalse(r.acceptee)
        # Seule la partie gardée doit être libre.
        self.futur(self.jean, de=14, acceptee=True)
        self.assertContains(self.envoyer("reservation_traiter", r.pk, accepte="1", de="14:00", a="16:00"), "déjà pris")
        self.envoyer("reservation_traiter", r.pk, accepte="1", de="15:00", a="16:00", motif="Répétition")
        r.refresh_from_db()
        self.assertEqual((r.acceptee, localtime(r.debut).hour, localtime(r.fin).hour), (True, 15, 16))
        page = self.public.get(reverse("acces", args=[self.jeton]))
        self.assertContains(page, "Horaires réduits, vous aviez demandé 14:00 – 17:00. Motif : Répétition")

    def test_heures_reduites_annoncees_a_l_utilisateur(self):
        self.regler(orgue_direct=False)
        entiere, reduite = self.reserver(self.ana), self.reserver(self.ana, "16:00", "18:00")
        self.entrer(self.gestion)
        self.envoyer("reservation_traiter", entiere.pk, accepte="1", de="14:00", a="15:00")
        self.assertNotIn("Horaires réduits", self.avis(self.ana)[0])
        self.envoyer("reservation_traiter", reduite.pk, accepte="1", de="16:00", a="17:00")
        self.assertTrue(any("vous aviez demandé 16:00 – 18:00" in avis for avis in self.avis(self.ana)))

    def test_ne_forge_ni_titulaire_ni_contact(self):
        self.regler(orgue_direct_exterieurs=True)
        self.demander(exterieur=self.jean.pk, personne=self.ana.pk, groupe="Autre", contact="0600000000")
        r = Reservation.objects.get()
        self.assertEqual((r.exterieur, r.personne, r.groupe, r.contact), (self.paul, None, "", ""))

    def test_annuler_seulement_les_siennes_et_a_venir(self):
        miennes, a_jean = self.futur(self.paul), self.futur(self.jean, de=16)
        passee = Reservation.objects.create(orgue=self.orgue, debut=now() - timedelta(hours=2), fin=now() - timedelta(hours=1), exterieur=self.paul, acceptee=True)
        for r in (a_jean, passee):
            self.public.post(self.annuler_url, {"reservation": r.pk})
        self.public.post(self.annuler_url, {"reservation": "x"})
        self.public.get(self.annuler_url, {"reservation": miennes.pk})
        self.assertEqual(Reservation.objects.count(), 3)
        self.public.post(self.annuler_url, {"reservation": miennes.pk})
        self.assertEqual(set(Reservation.objects.all()), {a_jean, passee})
        self.assertIn("Paul annule", self.avis(self.gestion)[0])

    def test_aucun_nom_d_autrui_dans_les_pages_ni_le_conflit(self):
        self.regler(orgue_direct_exterieurs=True)
        self.futur(self.jean, acceptee=True)
        self.reserver(self.ana, "10:00", "11:00", note="Note privée")
        [brouillon] = self.office("12:00", titre="Obsèques de Dupont")
        for de, a in (("14:00", "15:00"), ("10:00", "11:00"), ("12:00", "13:00")):
            page = self.demander(de, a)
            self.assertContains(page, "déjà pris")
            self.assertEqual(page.status_code, 200)
            for interdit in ("Jean", "ana Test", "Dupont", "Note privée", "Obsèques"):
                self.assertNotContains(page, interdit)
        self.assertNotContains(self.demander("12:00", "13:00"), "occupé")
        self.assertFalse(Reservation.objects.filter(exterieur=self.paul).exists())
        acces = self.public.get(reverse("acces", args=[self.jeton])).content.decode()
        self.assertNotIn("Jean", acces)

    def test_trente_creneaux_a_venir_au_plus(self):
        Instance.objects.update(orgue_direct_exterieurs=True)  # vaut aussi sans validation
        for n in range(30):
            self.futur(self.paul, jour=f"2100-04-{n + 1:02d}")
        self.assertContains(self.demander(), "Vous avez déjà 30 créneaux")
        self.assertEqual(Reservation.objects.count(), 30)

    def test_la_case_est_dans_le_formulaire_de_l_exterieur(self):
        self.entrer(self.compte("liens@exemple.org", "gerer_exterieurs"))
        self.assertNotIn("peut_reserver_orgue", self.lire("exterieur_modifier", self.paul.pk).context["form"].fields)
        self.entrer(self.compte("deux@exemple.org", "gerer_exterieurs", "gerer_orgues"))
        self.assertIn("peut_reserver_orgue", self.lire("exterieur_modifier", self.paul.pk).context["form"].fields)
        self.envoyer("exterieur_modifier", self.paul.pk, nom="Paul", couleur=self.paul.couleur)
        self.paul.refresh_from_db()
        self.assertFalse(self.paul.peut_reserver_orgue)


class RequetesTests(OrguesBase):
    """Le nombre de requêtes ne dépend pas du nombre de lignes."""

    def compter(self, nom, *args, **parametres):
        with CaptureQueriesContext(connection) as requetes:
            self.assertEqual(self.lire(nom, *args, **parametres).status_code, 200)
        return len(requetes)

    def test_signalements_et_semaine(self):
        self.entrer(self.gestion)
        signaler = lambda **champs: Signalement.objects.create(orgue=self.orgue, texte="Ça corne", **champs)  # noqa: E731
        principal, seul = signaler(), signaler()
        Orgue.objects.create(nom="Positif", lieu=Lieu.objects.create(nom="Chapelle"))  # deux orgues : la semaine nomme celui de chaque ligne

        def ajouter():
            jour = now() + timedelta(days=400)  # hors de la semaine affichée
            r = Reservation.objects.create(orgue=self.orgue, debut=jour, fin=jour + timedelta(hours=1), personne=self.ana, acceptee=True)
            Photo.objects.create(signalement=signaler(principal=principal, reservation=r), image="x.jpg")
            signaler()
            Entretien.objects.create(orgue=self.orgue, date=localdate(), objet="Accord")

        pages = [("signalements", ()), ("signalement_suivre", (seul.pk,)), ("orgues", ())]
        ajouter()
        for nom, args in pages:
            self.lire(nom, *args)  # ce qui se garde d'une page à l'autre
        avant = [self.compter(nom, *args) for nom, args in pages]
        for _n in range(3):
            ajouter()
        self.assertEqual([self.compter(nom, *args) for nom, args in pages], avant)


class SimultaneTests(TransactionTestCase):
    """Hors de `OrguesBase` : chaque demande a sa propre transaction, comme en service."""

    def test_un_seul_obtient_le_creneau(self):
        orgue = Orgue.objects.create(nom="Grand orgue", lieu=Lieu.objects.create(nom="Église"))
        clients = []
        for n in range(6):
            compte = Utilisateur.objects.create(email=f"o{n}@exemple.org", prenom="O", nom=str(n))
            compte.user_permissions.set(Permission.objects.filter(codename__in=["voir_orgues", "reserver_orgue"]))  # droits propres : le modèle ne suffit plus
            clients.append(Client())
            clients[-1].force_login(compte)
        depart = Barrier(len(clients))

        def reserver(client):
            depart.wait()
            donnees = {"orgue": orgue.pk, "date": JOUR, "de": "14:00", "a": "15:00", "nature": "travail"}
            try:
                return client.post(reverse("reservation_creer"), donnees).status_code
            finally:
                connection.close()

        with ThreadPoolExecutor(len(clients)) as fils:
            codes = list(fils.map(reserver, clients))
        self.assertEqual((sorted(codes), Reservation.objects.count()), ([200] * 5 + [302], 1))


class PrecisionsTests(OrguesBase):
    def setUp(self):
        super().setUp()
        dossier = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, dossier)
        fichiers = override_settings(MEDIA_ROOT=dossier)
        fichiers.enable()
        self.addCleanup(fichiers.disable)
        Orgue.objects.update(composition="Grand orgue (I)\nMontre 8\nFlûte 4\n\nPédale\nSoubasse 16")
        self.entrer(self.ana)

    def image(self, nom="a.jpg", format="JPEG", cote=3000):
        contenu, exif = BytesIO(), Image.Exif()
        exif[0x010F] = "AppareilSecret"
        Image.new("RGB", (cote, 100), "red").save(contenu, format, exif=exif)
        return SimpleUploadedFile(nom, contenu.getvalue())

    def signaler(self, **champs):
        self.page = self.envoyer("signalement_creer", **{"organ": self.orgue.pk, "genre": "probleme", "texte": "Ça corne"} | champs)
        return Signalement.objects.first()

    def test_claviers_jeux_et_notes(self):
        page = self.lire("signalement_creer", organ=self.orgue.pk)
        self.assertContains(page, "Montre 8")
        s = self.signaler(clavier=["1", "9"], jeu=["0-0", "0-1", "1-0", "7-7"], note=["0", "1", "2", "3", "12", "x"])
        attendu = [["Claviers", "Pédale"], ["Jeux", "I Grand orgue : tous ; Pédale : tous"], ["Notes", "Do1 à Ré♯1, Do2"]]
        self.assertEqual(s.precisions, attendu)
        self.assertContains(self.page, "Do1 à Ré♯1")
        self.assertEqual(self.signaler(note=[str(n) for n in range(61)]).precisions, [["Notes", "toutes"]])
        self.assertEqual(self.signaler().precisions, [])

    def test_rien_a_preciser_sans_composition(self):
        Orgue.objects.update(composition="Trois claviers, à vérifier.")
        self.assertNotContains(self.lire("signalement_creer", organ=self.orgue.pk), 'name="note"')
        self.assertEqual(self.signaler(note=["1"]).precisions, [])
        for valeur in ("", "x", "9" * 12):
            self.assertEqual(self.lire("signalement_creer", organ=valeur).status_code, 200)

    def test_photos(self):
        s = self.signaler(photos=[self.image(), self.image("b.png", "PNG", 50)])
        grande, petite = s.photo_set.all()
        contenu = b"".join(self.lire("photo", grande.pk).streaming_content)
        self.assertNotIn(b"AppareilSecret", contenu)
        self.assertEqual(Image.open(BytesIO(contenu)).size, (2000, 67))
        self.assertContains(self.page, reverse("photo", args=[petite.pk]))
        self.entrer(self.bob)
        self.assertEqual(self.lire("photo", grande.pk).status_code, 404)
        self.entrer(self.gestion)
        self.assertEqual(self.lire("photo", grande.pk).status_code, 200)

    def test_grande_photo_decodee_deja_reduite(self):
        contenu, tailles = BytesIO(), []
        Image.new("RGB", (4000, 4000), "red").save(contenu, "JPEG")
        redresser = lambda image: tailles.append(image.size) or image  # noqa: E731
        with mock.patch("orgues.forms.ImageOps.exif_transpose", side_effect=redresser):
            sortie = ChampPhotos().reduire(SimpleUploadedFile("a.jpg", contenu.getvalue()))
        self.assertEqual((tailles, Image.open(sortie).size), ([(2000, 2000)], (2000, 2000)))

    def test_photos_refusees(self):
        faux = SimpleUploadedFile("a.jpg", b"<script>alert(1)</script>")
        for photos, message in (([faux], "pas une photo lisible"), ([self.image(cote=10) for _n in range(6)], "5 photos au plus")):
            self.assertIsNone(self.signaler(photos=photos))
            self.assertContains(self.page, message)
        self.assertFalse(Photo.objects.exists())

    def test_archiver_seulement_ce_qui_est_regle(self):
        s = self.signaler()
        self.assertEqual(self.envoyer("signalement_archiver", s.pk, archive="1").status_code, 403)
        self.entrer(self.gestion)
        self.assertContains(self.envoyer("signalement_archiver", s.pk, archive="1"), "Seul un sujet réglé")
        self.envoyer("signalement_suivre", s.pk, etat="regle")
        self.envoyer("signalement_archiver", s.pk, archive="1")
        self.assertNotContains(self.lire("signalements"), "Ça corne")
        self.assertContains(self.lire("signalements", archived=1), "Ça corne")
        page = self.lire("orgue", self.orgue.pk)
        self.assertContains(page, "Ça corne")
        self.assertContains(page, '<details class="carte suivi"><summary><h3>Réglé (1)')
        self.envoyer("signalement_suivre", s.pk, etat="cours")  # rouvert
        self.assertContains(self.lire("signalements"), "Ça corne")
        self.assertContains(self.lire("orgue", self.orgue.pk), '<details class="carte suivi" open><summary><h3>En cours (1)')

    def test_suivi_de_l_orgue_pour_l_auteur_seul(self):
        self.signaler()
        self.assertContains(self.lire("orgue", self.orgue.pk), "Ça corne")
        self.entrer(self.bob)
        self.assertNotContains(self.lire("orgue", self.orgue.pk), "Ça corne")


class LotF8Tests(OrguesBase):
    def test_entretien_facteur_au_vol_et_objets_proposes(self):
        self.entrer(self.gestion)
        demain = localdate() + timedelta(days=3)
        self.envoyer("orgue_entretien", self.orgue.pk, date=demain.isoformat(), objet="Accord", nouveau_facteur="Maison Exemple")
        e = Entretien.objects.get()
        self.assertEqual((e.facteur.nom, e.est_passe), ("Maison Exemple", False))
        self.assertContains(self.lire("orgue", self.orgue.pk), "Prévu")
        self.assertContains(self.lire("orgue_entretien", self.orgue.pk), '<option value="Accord">')
        self.envoyer("orgue_entretien", self.orgue.pk, date=demain.isoformat(), objet="Relevage", nouveau_facteur="maison exemple")
        self.assertEqual(Facteur.objects.count(), 1)  # la fiche existante est réutilisée
        refus = self.envoyer("orgue_entretien", self.orgue.pk, date=demain.isoformat(), objet="X", facteur=e.facteur.pk, nouveau_facteur="Autre")
        self.assertEqual(Entretien.objects.count(), 2)
        self.assertContains(refus, "pas les deux")
        self.envoyer("facteur_modifier", e.facteur.pk, nom="Maison Exemple", contact="02 00 00 00 00")
        self.assertContains(self.lire("facteurs"), "02 00 00 00 00")
        self.entrer(self.ana)
        self.assertEqual(self.lire("facteurs").status_code, 403)

    def test_orgue_facteur_choisi_ou_cree_sans_toucher_l_inventaire(self):
        self.entrer(self.gestion)
        base = {"nom": "Grand", "lieu": self.orgue.lieu_id}
        self.envoyer("orgue_modifier", self.orgue.pk, **base, nouveau_facteur="Maison Neuve")
        self.orgue.refresh_from_db()
        self.assertEqual((self.orgue.facteur, Facteur.objects.filter(nom="Maison Neuve").count()), ("Maison Neuve", 1))
        self.envoyer("orgue_modifier", self.orgue.pk, **base, facteur="Maison Neuve")  # choisi dans l'annuaire
        self.assertEqual(Facteur.objects.count(), 1)
        refus = self.envoyer("orgue_modifier", self.orgue.pk, **base, facteur="Maison Neuve", nouveau_facteur="Autre")
        self.assertContains(refus, "pas les deux")
        Orgue.objects.filter(pk=self.orgue.pk).update(facteur="Cavaillé-Coll")  # repris de l'Inventaire : conservé sans fiche
        self.assertContains(self.lire("orgue_modifier", self.orgue.pk), "Cavaillé-Coll")
        self.assertEqual(Facteur.objects.count(), 1)

    def test_signalement_numero_et_recherche(self):
        s = Signalement.objects.create(orgue=self.orgue, auteur=self.ana, texte="Cornement A")
        Signalement.objects.create(orgue=self.orgue, auteur=self.ana, texte="Cornement B")
        self.entrer(self.gestion)
        page = self.lire("signalements", number=f"#{s.pk}")
        self.assertContains(page, "Cornement A")
        self.assertNotContains(page, "Cornement B")
        self.assertContains(page, f'<small class="doux ref">{s.pk}</small><span class="sep"> · </span>{s}')
        self.assertContains(self.lire("signalement_suivre", s.pk), f'<small class="doux ref">{s.pk}</small><span class="sep"> · </span>')
        self.assertNotContains(self.lire("signalements", number="abc"), "Cornement A")

    def test_entretien_bloque_des_creneaux_ou_toute_la_journee(self):
        self.entrer(self.gestion)
        jour = localdate() + timedelta(days=2)
        self.envoyer("orgue_entretien", self.orgue.pk, date=jour.isoformat(), date_fin=(jour + timedelta(days=1)).isoformat(), objet="Relevage")
        page = self.lire("orgues", orgue=self.orgue.pk, date=jour.isoformat())
        self.assertContains(page, "Toute la journée")
        self.assertTrue(self.reserver(self.gestion, "10:00", "11:00", date=jour.isoformat()))  # ne bloque rien
        e = Entretien.objects.get()
        donnees = {"orgue": self.orgue.pk, "date": jour.isoformat(), "de": "14:00", "a": "15:00", "nature": "travail"}
        self.client.post(reverse("reservation_creer") + f"?maintenance={e.pk}", donnees)
        r = Reservation.objects.get(entretien=e)
        self.assertEqual((r.nature, r.acceptee, r.personne), ("entretien", True, None))
        self.assertIsNone(self.reserver(self.ana, "14:30", "15:30", date=jour.isoformat()))  # le créneau bloque
        page = self.lire("orgues", orgue=self.orgue.pk, date=jour.isoformat())
        self.assertNotContains(page, "Relevage")  # des créneaux : plus d'événement « toute la journée »

    def test_filtre_par_type(self):
        self.entrer(self.gestion)
        jour = localdate() + timedelta(days=2)
        self.reserver(self.gestion, "10:00", "11:00", date=jour.isoformat(), motif="x")
        Entretien.objects.create(orgue=self.orgue, date=jour, objet="Accord")
        lire = lambda *types: self.client.get(reverse("orgues"), {"organ": self.orgue.pk, "date": jour.isoformat(), "type": types}).content.decode().split("Mes réservations")[0]  # noqa: E731
        self.assertIn("Accord", lire())
        self.assertNotIn("Accord", lire("internal"))
        self.assertIn("10:00", lire("internal"))
        self.assertNotIn("10:00", lire("maintenance"))
        self.assertIn("Accord", lire("maintenance", "public"))
        self.assertNotIn("10:00", lire("maintenance", "public"))

    def test_fusion_par_la_gestion(self):
        principal = Signalement.objects.create(orgue=self.orgue, auteur=self.ana, texte="Cornement A")
        autre = Signalement.objects.create(orgue=self.orgue, auteur=self.bob, texte="Cornement B")
        self.entrer(self.gestion)
        self.envoyer("signalement_fusionner", autre.pk, principal=principal.pk)
        autre.refresh_from_db()
        self.assertEqual(autre.principal, principal)
        page = self.lire("signalements")
        self.assertContains(page, "Cornement B")  # lu sous le principal
        self.assertEqual(len(page.context["suivis"]), 1)
        self.envoyer("signalement_suivre", principal.pk, etat="regle", notes="")
        autre.refresh_from_db()
        self.assertEqual(autre.etat, "regle")
        self.assertIn("est suivi", self.avis(self.bob)[0])
        self.envoyer("signalement_fusionner", autre.pk, principal="")  # détaché
        autre.refresh_from_db()
        self.assertIsNone(autre.principal)
        self.entrer(self.ana)
        self.assertEqual(self.client.post(reverse("signalement_fusionner", args=[autre.pk]), {"principal": principal.pk}).status_code, 403)

    def test_public_meme_probleme(self):
        Orgue.objects.update(jeton_public="code", composition="Grand orgue (I)\nMontre 8\nFlûte 4")
        existant = Signalement.objects.create(orgue=self.orgue, auteur=self.ana, texte="Secret du premier", notes="Note privée", precisions=[["Claviers", "tous"]])
        public, adresse = Client(), reverse("signaler_lien", args=["code"])
        donnees = {"genre": "probleme", "accord": "on", "texte": "Même chose", "clavier": ["0"]}
        page = public.post(adresse, donnees)
        self.assertContains(page, "C'est le même problème ?")
        for interdit in ("Secret du premier", "Note privée", "ana Test"):
            self.assertNotContains(page, interdit)
        self.assertEqual(Signalement.objects.count(), 1)  # rien n'est enregistré avant la réponse
        public.post(adresse, donnees | {"meme": "0"})
        self.assertEqual(Signalement.objects.filter(principal=None).count(), 2)
        public.post(adresse, donnees | {"meme": existant.pk})
        self.assertEqual(existant.rattaches.count(), 1)
        public.post(adresse, donnees | {"meme": "999999"})  # une valeur forgée ne rattache rien
        self.assertEqual(existant.rattaches.count(), 1)
        self.assertNotContains(public.post(adresse, {"genre": "besoin", "texte": "Autre", "clavier": ["0"]}), "même problème ?")

    def test_creation_propose_l_import(self):
        self.entrer(self.gestion)
        page = self.lire("orgue_creer")
        self.assertContains(page, "Évitez la saisie à la main")
        reponse = self.envoyer("orgue_creer", nom="Positif", lieu=self.lieu.pk, inventaire="https://inventaire-des-orgues.fr/detail/x")
        self.assertContains(reponse, "Voulez-vous importer les informations de l")
        sans = self.envoyer("orgue_creer", nom="Chœur", lieu=self.lieu.pk)
        self.assertNotContains(sans, "Voulez-vous importer")


class EffacementDemandesTests(OrguesBase):
    """R1 : suppression, correction et effacement automatique des demandes publiques et des réservations saisies par la gestion."""

    def ancienne(self, jours, **champs):
        debut = now() - timedelta(days=jours)
        champs = {"publique": True, "groupe": "Paroisse", "contact": "06", "email": "a@exemple.org", "note": "n"} | champs
        return Reservation.objects.create(orgue=self.orgue, debut=debut, fin=debut + timedelta(hours=1), **champs)

    def admin(self):
        from django.core.management import call_command

        call_command("create_admin", "admin@exemple.org", "--first-name=A", "--last-name=B", stdout=mock.Mock())
        self.entrer(Utilisateur.objects.get(email="admin@exemple.org"))

    def passe(self):
        from django.core.management import call_command

        call_command("erase_data", stdout=mock.Mock())

    def test_supprimer_et_corriger_par_la_gestion(self):
        refusee = self.ancienne(5, refusee=True, traitee_le=now())
        future = Reservation.objects.create(orgue=self.orgue, debut=now() + timedelta(days=3), fin=now() + timedelta(days=3, hours=1), publique=True, groupe="X")
        self.entrer(self.ana)
        self.assertEqual(self.lire("reservation_supprimer", refusee.pk).status_code, 403)
        self.entrer(self.gestion)
        self.assertEqual(self.lire("reservation_supprimer", future.pk).status_code, 404)  # ni refusée ni passée
        self.assertEqual(self.envoyer("reservation_corriger", future.pk, groupe="Corrigé", contact="07", email="b@exemple.org", motif="", note="").status_code, 200)
        future.refresh_from_db()
        self.assertEqual((future.groupe, future.contact), ("Corrigé", "07"))
        self.envoyer("reservation_supprimer", refusee.pk)
        self.assertFalse(Reservation.objects.filter(pk=refusee.pk).exists())

    def test_corriger_sans_coordonnees_pour_un_compte(self):
        """Elles échapperaient à l'effacement automatique ; celles déjà saisies restent retirables."""
        sienne = self.ancienne(5, publique=False, personne=self.ana, groupe="", contact="", email="")
        self.entrer(self.gestion)
        self.assertEqual(list(self.lire("reservation_corriger", sienne.pk).context["form"].fields), ["motif", "note"])
        self.envoyer("reservation_corriger", sienne.pk, groupe="X", contact="07", email="b@exemple.org", motif="Essai", note="")
        sienne.refresh_from_db()
        self.assertEqual((sienne.groupe, sienne.contact, sienne.email, sienne.motif), ("", "", "", "Essai"))
        Reservation.objects.filter(pk=sienne.pk).update(email="b@exemple.org")
        self.envoyer("reservation_corriger", sienne.pk, email="", motif="", note="")
        sienne.refresh_from_db()
        self.assertEqual(sienne.email, "")

    def test_rien_ne_s_efface_sans_apercu_valide(self):
        vieille = self.ancienne(200, refusee=True, traitee_le=now() - timedelta(days=200))
        self.passe()
        self.assertTrue(Reservation.objects.filter(pk=vieille.pk).exists())
        self.admin()
        page = self.client.get(reverse("reglages_donnees"))
        self.assertContains(page, "Effacement inactif")
        self.assertEqual(page.context["apercu"][0][1], 1)
        self.assertContains(self.client.post(reverse("donnees_valider"), follow=True), "Effacement automatique activé")
        self.passe()
        self.assertFalse(Reservation.objects.filter(pk=vieille.pk).exists())

    def test_les_coordonnees_suivent_la_derniere_reservation_de_la_meme_adresse(self):
        donnees.valider(Instance.objects.get())
        ancienne = self.ancienne(200, acceptee=True)
        recente = self.ancienne(10, acceptee=True, email="A@Exemple.org")
        a_venir = self.ancienne(-10, acceptee=True, email="c@exemple.org")
        avant_a_venir = self.ancienne(200, acceptee=True, email="c@exemple.org")
        parties = [self.ancienne(j, acceptee=True, email="b@exemple.org") for j in (200, 150)]
        seule = self.ancienne(200, acceptee=True, email="d@exemple.org")
        self.ancienne(10, refusee=True, traitee_le=now(), email="d@exemple.org")  # ne prolonge pas
        self.ancienne(10, email="d@exemple.org")  # sans réponse : non plus
        self.ancienne(10, acceptee=True, publique=False, personne=self.ana, email="d@exemple.org")  # au nom d'un compte
        marquee = self.ancienne(200, acceptee=True, email="e@exemple.org")
        self.ancienne(10, acceptee=True, annulee=True, email="e@exemple.org")  # n'a pas eu lieu : ne prolonge pas
        sans_adresse = self.ancienne(200, acceptee=True, email="")
        self.ancienne(10, acceptee=True, email="")
        self.passe()
        for r in (ancienne, recente, a_venir, avant_a_venir):
            r.refresh_from_db()
            self.assertTrue(r.email and r.contact and r.note)
        for r in (*parties, seule, marquee, sans_adresse):
            r.refresh_from_db()
            self.assertEqual((r.email, r.contact, r.note), ("", "", ""))

    def test_precision_et_note_effacees_meme_si_le_groupe_revient(self):
        donnees.valider(Instance.objects.get())
        ancienne = self.ancienne(400, acceptee=True, motif="libre", suivi="Mme X absente", email="f@exemple.org")  # plus de 12 mois
        deja = self.ancienne(500, acceptee=True, groupe="(effacé)", contact="", email="", note="", suivi="Mme X absente")  # effacée avant que la note après coup ne le soit
        recente = self.ancienne(300, acceptee=True, suivi="gardée")
        self.ancienne(10, acceptee=True, email="F@exemple.org")  # le groupe revient : garde nom, e-mail et téléphone
        self.passe()
        ancienne.refresh_from_db()
        self.assertEqual((ancienne.groupe, ancienne.motif, ancienne.note, ancienne.suivi), ("Paroisse", "", "", ""))
        deja.refresh_from_db()
        recente.refresh_from_db()
        self.assertEqual((deja.suivi, recente.suivi), ("", "gardée"))
        self.assertEqual((ancienne.email, ancienne.contact), ("f@exemple.org", "06"))

    def test_le_nom_suit_la_derniere_reservation_meme_sans_e_mail(self):
        from orgues.effacement import EFFACE

        self.regler(durees_donnees={"orgue_nom": 24})
        donnees.valider(Instance.objects.get())
        depart = now()
        premiere = self.ancienne(0, acceptee=True)
        with mock.patch("socle.donnees.now", return_value=depart + timedelta(days=120)):
            self.passe()
        premiere.refresh_from_db()
        self.assertEqual((premiere.email, premiere.contact, premiere.groupe), ("", "", "Paroisse"))
        seconde = self.ancienne(-365, acceptee=True, email="A@Exemple.org")  # revient un an après, l'e-mail déjà effacé
        for jours, nom in ((730, "Paroisse"), (365 + 730, EFFACE)):
            with mock.patch("socle.donnees.now", return_value=depart + timedelta(days=jours)):
                self.passe()
            for r in (premiere, seconde):
                r.refresh_from_db()
                self.assertEqual((r.groupe, bool(r.empreinte)), (nom, nom != EFFACE))

    def test_ce_qui_ne_prolonge_pas_le_nom(self):
        from orgues.effacement import EFFACE

        donnees.valider(Instance.objects.get())
        cas = {
            "refusee": {"refusee": True, "traitee_le": now()},
            "attente": {},
            "annulee": {"acceptee": True, "annulee": True},
            "compte": {"acceptee": True, "publique": False, "personne": self.ana},
        }
        effacees = [self.ancienne(400, acceptee=True, email="")]  # sans e-mail : comptée seule
        self.ancienne(10, acceptee=True, email="")
        for nom, champs in cas.items():
            effacees.append(self.ancienne(400, acceptee=True, email=f"{nom}@exemple.org"))
            self.ancienne(-10, email=f"{nom}@exemple.org", **champs)
        gardee = self.ancienne(400, acceptee=True, email="futur@exemple.org")
        self.ancienne(-10, acceptee=True, email="futur@exemple.org")
        self.passe()
        for r in effacees:
            r.refresh_from_db()
            self.assertEqual((r.groupe, r.empreinte), (EFFACE, ""))
        gardee.refresh_from_db()
        self.assertEqual(gardee.groupe, "Paroisse")

    def test_empreinte_oubliee_a_la_correction_et_absente_du_journal(self):
        demande = self.ancienne(100, acceptee=True)
        self.assertNotIn("a@exemple.org", demande.empreinte)
        self.assertEqual(self.ancienne(5, publique=False, personne=self.ana).empreinte, "")
        self.entrer(self.gestion)
        corriger = lambda **champs: self.envoyer("reservation_corriger", demande.pk, **{"groupe": "Paroisse", "contact": "", "email": "", "motif": "", "note": ""} | champs)
        avant = demande.empreinte
        corriger(email="b@exemple.org")
        demande.refresh_from_db()
        self.assertNotIn(demande.empreinte, ("", avant))
        for e in (avant, demande.empreinte):
            self.assertFalse(Journal.objects.filter(detail__icontains=e).exists())
        self.assertFalse(Journal.objects.filter(detail__icontains="empreinte").exists())
        Reservation.objects.filter(pk=demande.pk).update(email="")  # effacement automatique
        corriger(note="x")
        demande.refresh_from_db()
        self.assertTrue(demande.empreinte)  # le lien reste
        corriger(groupe="Anonyme")
        demande.refresh_from_db()
        self.assertEqual(demande.empreinte, "")

    def test_journal_sans_les_textes_du_demandeur(self):
        demande = self.ancienne(5, acceptee=True, groupe="Avant", motif="Avant", note="Avant", suivi="Avant")
        self.entrer(self.gestion)
        self.envoyer("reservation_corriger", demande.pk, groupe="Après", contact="", email="", motif="Après", note="Après")
        self.envoyer("reservation_noter", demande.pk, suivi="Après")
        details = list(Journal.objects.filter(action__startswith="Correction après coup").values_list("detail", flat=True))
        self.assertEqual(len(details), 2)
        for champ in ("groupe", "motif", "note", "suivi"):
            self.assertIn(str(Reservation._meta.get_field(champ).verbose_name), " ".join(details))
        self.assertNotIn("Avant", " ".join(details))
        self.assertNotIn("Après", " ".join(details))

    def test_migration_remplit_les_empreintes(self):
        from importlib import import_module

        from django.apps import apps

        avec, sans, interne = self.ancienne(400, acceptee=True), self.ancienne(400, email=""), self.ancienne(400, publique=False, personne=self.ana)
        attendue = avec.empreinte
        Reservation.objects.update(empreinte="")
        import_module("orgues.migrations.0018_empreinte").remplir(apps, None)
        for r, valeur in ((avec, attendue), (sans, ""), (interne, "")):
            r.refresh_from_db()
            self.assertEqual(r.empreinte, valeur)

    def test_effacement_selon_les_durees_et_idempotent(self):
        donnees.valider(Instance.objects.get())
        recente = self.ancienne(10, refusee=True, traitee_le=now())
        sans = self.ancienne(100)
        acceptee = self.ancienne(100, acceptee=True, traitee_le=now())
        ancienne = self.ancienne(400, acceptee=True, traitee_le=now(), motif="libre", email="z@exemple.org")
        interne = Reservation.objects.create(orgue=self.orgue, debut=now() - timedelta(days=500), fin=now() - timedelta(days=500) + timedelta(hours=1), personne=self.ana, contact="09")
        self.passe()
        self.passe()
        self.assertTrue(Reservation.objects.filter(pk=recente.pk).exists())
        self.assertFalse(Reservation.objects.filter(pk=sans.pk).exists())
        acceptee.refresh_from_db(), ancienne.refresh_from_db(), interne.refresh_from_db()
        self.assertEqual((acceptee.contact, acceptee.email, acceptee.note, acceptee.groupe), ("", "", "", "Paroisse"))
        self.assertEqual((ancienne.groupe, ancienne.motif), ("(effacé)", ""))
        self.assertEqual(interne.contact, "09")  # au nom d'un compte : ses propres règles
        self.regler(durees_donnees={"orgue_refusee": 1})
        self.assertEqual(Reservation.objects.filter(pk=recente.pk).count(), 1)

    def test_saisie_par_la_gestion_memes_regles(self):
        donnees.valider(Instance.objects.get())
        saisie = {"publique": False, "acceptee": True, "motif": "libre", "suivi": "s"}
        ancienne = self.ancienne(400, **saisie, email="g@exemple.org")
        moyenne = self.ancienne(200, **saisie, email="h@exemple.org")
        seule = self.ancienne(400, **saisie, email="")
        revenue = self.ancienne(400, **saisie, email="R@exemple.org")
        self.ancienne(-10, acceptee=True, email="r@exemple.org")  # revient par le formulaire public : même personne
        demande = self.ancienne(400, acceptee=True, email="p@exemple.org")
        self.ancienne(-10, **saisie, email="P@exemple.org")  # et dans l'autre sens
        exterieur = Exterieur.objects.create(nom="Passage")
        entretien = Entretien.objects.create(orgue=self.orgue, date=localdate(), objet="Accord")
        autres = [self.ancienne(400, **saisie, **titulaire) for titulaire in ({"personne": self.ana}, {"exterieur": exterieur}, {"entretien": entretien})]
        self.passe()
        for r in (ancienne, moyenne, seule, revenue, demande, *autres):
            r.refresh_from_db()
        for r in (ancienne, seule):
            self.assertEqual((r.groupe, r.email, r.contact, r.note, r.motif, r.suivi, r.empreinte), ("(effacé)", "", "", "", "", "", ""))
        self.assertEqual((moyenne.groupe, moyenne.email, moyenne.contact, moyenne.note, moyenne.suivi), ("Paroisse", "", "", "", "s"))
        for r in (revenue, demande):
            self.assertEqual((r.groupe, r.contact, r.note), ("Paroisse", "06", ""))
        for r in autres:
            self.assertEqual((r.groupe, r.contact, r.suivi, r.empreinte), ("Paroisse", "06", "s", ""))

    def test_effacer_un_demandeur(self):
        ancienne = self.ancienne(200, acceptee=True, publique=False)
        self.ancienne(5, refusee=True, email="A@Exemple.org", suivi="s", motif="m")
        self.ancienne(-10, acceptee=True)
        Reservation.objects.filter(pk=ancienne.pk).update(email="", contact="")  # déjà passée par l'effacement automatique
        autre = self.ancienne(5, acceptee=True, email="b@exemple.org")
        compte = self.ancienne(5, acceptee=True, publique=False, personne=self.ana)
        self.entrer(self.ana)
        self.assertEqual(self.envoyer("reservation_effacer", ancienne.pk).status_code, 403)
        self.entrer(self.gestion)
        self.assertEqual(self.envoyer("reservation_effacer", compte.pk).status_code, 404)
        adresse = reverse("reservation_effacer", args=[ancienne.pk])
        self.assertContains(self.lire("reservation", ancienne.pk), adresse)
        self.assertContains(self.lire("orgues_demandes"), "Effacer ce demandeur")
        self.assertNotContains(self.lire("reservation", compte.pk), "Effacer ce demandeur")
        self.assertContains(self.client.get(adresse), "3 réservation(s), dont 1 à venir")
        self.assertFalse(Reservation.objects.filter(groupe="(effacé)").exists())  # la visite ne fait que demander
        self.assertContains(self.envoyer("reservation_effacer", ancienne.pk, reservations=[]), "Cochez au moins une réservation")
        self.envoyer("reservation_effacer", ancienne.pk, reservations=[ancienne.pk, autre.pk])  # pas du groupe : tout est refusé
        self.assertFalse(Reservation.objects.filter(groupe="(effacé)").exists())
        siennes = [r.pk for r in ancienne.du_meme_demandeur()]
        self.assertContains(self.envoyer("reservation_effacer", ancienne.pk, reservations=siennes), "effacées sur 3 réservation(s)")
        effacees = Reservation.objects.filter(groupe="(effacé)", email="", contact="", note="", motif="", suivi="", empreinte="")
        self.assertEqual((effacees.count(), Reservation.objects.count()), (3, 5))
        self.assertNotContains(self.lire("reservation", ancienne.pk), "Effacer ce demandeur")
        for r in (autre, compte):
            r.refresh_from_db()
            self.assertEqual((r.groupe, r.contact, r.note), ("Paroisse", "06", "n"))
        ligne = Journal.objects.get(action__startswith="Données personnelles effacées")
        self.assertNotIn("Paroisse", ligne.cible + ligne.detail)

    def test_effacer_sans_e_mail_ne_touche_que_celle_ci(self):
        premiere, seconde = (self.ancienne(5, publique=False, acceptee=True, email="") for _n in range(2))
        self.entrer(self.gestion)
        self.assertContains(self.lire("reservation_effacer", premiere.pk), "seule celle-ci est concernée")
        self.envoyer("reservation_effacer", premiere.pk, reservations=[premiere.pk])
        seconde.refresh_from_db()
        self.assertEqual(seconde.groupe, "Paroisse")

    def avec_copies(self, reservation):
        """Le nom recopié dans une ancienne notification et dans un signalement."""
        texte = f"{reservation.groupe} demande un orgue : {reservation}"
        avis = Notification.objects.create(destinataire=self.gestion, genre="orgues", texte=texte)
        return avis, Signalement.objects.create(orgue=self.orgue, reservation=reservation, nom=reservation.groupe, texte="Cornet muet")

    def test_effacer_seulement_les_cochees_et_leurs_copies(self):
        sienne = self.ancienne(5, acceptee=True, groupe="Jean")
        autre = self.ancienne(9, acceptee=True, groupe="Usurpateur")  # même adresse, tapée par quelqu'un d'autre
        copies, gardees = self.avec_copies(sienne), self.avec_copies(autre)
        Reservation.objects.filter(pk=sienne.pk).update(fin=sienne.fin - timedelta(minutes=30))  # réduite par la gestion
        self.entrer(self.gestion)
        page = self.lire("reservation_effacer", sienne.pk)
        for r in (sienne, autre):
            r.refresh_from_db()
            self.assertContains(page, f"{r.groupe} · {r}")
        self.assertContains(page, " checked", count=2)
        self.envoyer("reservation_effacer", sienne.pk, reservations=[sienne.pk])
        for r in (sienne, autre, copies[1], gardees[1]):
            r.refresh_from_db()
        self.assertEqual((sienne.groupe, sienne.email, copies[1].nom, copies[1].texte), ("(effacé)", "", "", "Cornet muet"))
        self.assertEqual((autre.groupe, autre.email, gardees[1].nom), ("Usurpateur", "a@exemple.org", "Usurpateur"))
        self.assertEqual(list(Notification.objects.filter(texte__contains="demande un orgue")), [gardees[0]])

    def test_effacement_automatique_du_nom_et_de_ses_copies(self):
        donnees.valider(Instance.objects.get())
        vieille, recente = self.ancienne(400, acceptee=True), self.ancienne(10, acceptee=True, email="b@exemple.org")
        copies, gardees = self.avec_copies(vieille), self.avec_copies(recente)
        self.passe()
        for s in (copies[1], gardees[1]):
            s.refresh_from_db()
        self.assertEqual((copies[1].nom, gardees[1].nom), ("", "Paroisse"))
        self.assertEqual(list(Notification.objects.filter(texte__contains="demande un orgue")), [gardees[0]])

    def test_migration_des_saisies_redemande_un_apercu(self):
        etendre = import_module("orgues.migrations.0019_reservations_gestion").etendre
        donnees.valider(Instance.objects.get())
        self.ancienne(5)
        etendre(apps, None)
        self.assertTrue(donnees.validee(Instance.objects.get(), "orgue_nom"))  # aucune saisie : rien ne change
        saisie = self.ancienne(5, publique=False, acceptee=True)
        attendue = saisie.empreinte
        Reservation.objects.filter(pk=saisie.pk).update(empreinte="")
        etendre(apps, None)
        saisie.refresh_from_db()
        self.assertEqual(saisie.empreinte, attendue)
        instance = Instance.objects.get()
        self.assertFalse(donnees.validee(instance, "orgue_nom"))
        self.assertTrue(donnees.validee(instance, "notification_lue"))

    def test_signalement_regle_perd_nom_et_photos(self):
        import os

        donnees.valider(Instance.objects.get())
        with tempfile.TemporaryDirectory() as dossier, override_settings(MEDIA_ROOT=dossier):
            def faire(etat, jours, nom="Passante"):
                s = Signalement.objects.create(orgue=self.orgue, nom=nom, texte="Cornet muet", etat=etat)
                Signalement.objects.filter(pk=s.pk).update(date=now() - timedelta(days=900), regle_le=now() - timedelta(days=jours) if etat == "regle" else None)
                photo = Photo.objects.create(signalement=s, image=SimpleUploadedFile("x.jpg", b"x"))
                return s, photo

            vieux, photo = faire("regle", 400)
            recent, _p = faire("regle", 30)
            ouvert, _q = faire("ouvert", 400)
            chemin = photo.image.path
            self.assertTrue(os.path.exists(chemin))
            self.passe()
            self.passe()
            vieux.refresh_from_db(), recent.refresh_from_db(), ouvert.refresh_from_db()
            self.assertEqual((vieux.nom, vieux.texte), ("", "Cornet muet"))
            self.assertFalse(os.path.exists(chemin))
            self.assertEqual(Photo.objects.filter(signalement=vieux).count(), 0)
            self.assertEqual((recent.nom, ouvert.nom), ("Passante", "Passante"))
            self.assertEqual(Photo.objects.count(), 2)

    def test_date_de_reglement(self):
        s = Signalement.objects.create(orgue=self.orgue, texte="t")
        autre = Signalement.objects.create(orgue=self.orgue, texte="u")
        self.assertIsNone(s.regle_le)
        self.entrer(self.gestion)
        self.envoyer("signalement_fusionner", autre.pk, principal=s.pk)
        self.envoyer("signalement_suivre", s.pk, etat="regle", notes="")
        s.refresh_from_db(), autre.refresh_from_db()
        self.assertTrue(s.regle_le and autre.regle_le)
        self.envoyer("signalement_suivre", s.pk, etat="cours", notes="")
        s.refresh_from_db(), autre.refresh_from_db()
        self.assertEqual((s.regle_le, autre.regle_le), (None, None))

    def test_durees_reglables_et_apercu_reinitialise(self):
        donnees.valider(Instance.objects.get())
        self.admin()
        page = self.client.get(reverse("reglages_donnees"))
        champs = {n: 12 for n in page.context["form"].fields if n.startswith("duree_")} | {"alertes_donnees": "on"}
        self.assertTrue(champs)
        self.client.post(reverse("reglages_donnees"), champs)
        instance = Instance.objects.get()
        self.assertEqual(instance.durees_donnees["orgue_refusee"], 12)
        self.assertIsNone(instance.apercu_valide_le)
        self.client.post(reverse("reglages_donnees"), champs)  # sans changement, l'aperçu validé ensuite reste
        self.client.post(reverse("donnees_valider"))
        self.client.post(reverse("reglages_donnees"), champs)
        self.assertIsNotNone(Instance.objects.get().apercu_valide_le)

    def test_titres_courts_et_detail_dans_une_aide(self):
        self.admin()
        page = self.client.get(reverse("reglages_donnees"))
        champs = {n: c for n, c in page.context["form"].fields.items() if n.startswith("duree_")}
        self.assertEqual(champs["duree_orgue_refusee"].label, "Demande d'orgue refusée")
        self.assertEqual(champs["duree_orgue_nom"].label, "Nom sur une réservation d'orgue")
        for nom, champ in champs.items():
            self.assertLess(len(champ.label), 50, nom)
            self.assertContains(page, f'aria-describedby="aide-{nom}"')
            self.assertContains(page, f'role="tooltip" id="aide-{nom}"')
        self.assertContains(page, "avec le même e-mail")

    def test_alerte_sur_la_page_des_demandes(self):
        self.ancienne(200, refusee=True, traitee_le=now() - timedelta(days=200))
        self.admin()
        self.assertContains(self.lire("orgues_demandes"), "dépassent leur durée")
        self.regler(alertes_donnees=False)
        self.assertNotContains(self.lire("orgues_demandes"), "dépassent leur durée")


class DebitPublicTests(OrguesBase):
    def refus(self, objet, maximum, donnees):
        requete = RequestFactory().post("/", donnees)
        form = forms.Form({})
        form.is_valid()
        return debit.refuser(requete, form, objet, maximum), form.non_field_errors()

    def test_piege_et_limite(self):
        self.assertEqual(self.refus("essai", 1, {"ne_pas_remplir": ""})[0], False)
        self.assertIn("Trop d'envois", self.refus("essai", 1, {})[1][0])
        self.assertIn("doit rester vide", self.refus("autre", 9, {"ne_pas_remplir": "robot"})[1][0])

    def test_pages_publiques_portent_le_piege(self):
        Instance.objects.update(orgue_public=True)
        self.assertContains(self.client.get(reverse("demander_orgue")), 'name="ne_pas_remplir"')
