from datetime import timedelta

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils.timezone import localdate, now

from orgues.models import Orgue, Reservation
from socle import donnees
from socle.depart import anonymiser
from socle.export import exporter
from socle.models import Instance, Journal, Lieu, Notification

from .models import Autorisation, Candidature, Exterieur, Poste, motif_blocage, sans_accord
from .tests import AffectationBase

PDF = b"%PDF-1.4 signe"


@override_settings(FICHIERS="/tmp/fichiers-tests-mineurs")
class MineursTests(AffectationBase):
    def setUp(self):
        super().setUp()
        Utilisateur = type(self.ana)
        Utilisateur.objects.filter(pk=self.responsable.pk).update(is_superuser=True)
        self.bob = self.compte("bob@exemple.org", modele="Organiste")
        self.enfant = self.ana
        self.enfant.mineur, self.enfant.majeur_le = True, localdate() + timedelta(days=365)
        self.enfant.save()

    def deposer(self, cible=None, genre="compte", contenu=PDF, nom="a.pdf"):
        cible = cible or self.enfant
        donnees_ = {"fichier": SimpleUploadedFile(nom, contenu), "responsable": "Parent", "contact": "p@exemple.org", "signee_le": localdate().isoformat()}
        return self.client.post(reverse(f"autorisation_{genre}", args=[cible.pk]), donnees_)

    def test_sans_autorisation_aucune_voie(self):
        self.assertIn("manquante", motif_blocage(self.enfant))
        self.affecter(self.enfant)
        self.assertIsNone(self.poste.personne)
        with self.assertRaises(Exception):
            self.poste.affecter(self.enfant)
        page = self.client.get(reverse("poste_affecter", args=[self.poste.pk]))
        self.assertContains(page, "autorisation des responsables manquante")

    def test_deux_requetes_pour_tous_les_mineurs(self):
        self.deposer()
        petits = [self.enfant, *(Exterieur.objects.create(nom=nom, mineur=True, majeur_le=self.enfant.majeur_le) for nom in "ABC")]
        Exterieur.objects.create(nom="Grand", mineur=True, majeur_le=localdate())
        with self.assertNumQueries(2):
            trouves = sans_accord()
        self.assertEqual(trouves, {p: motif for p in petits if (motif := motif_blocage(p))})
        self.assertEqual(len(trouves), 3)

    def test_candidature_bloquee_puis_permise(self):
        self.client.force_login(self.enfant)
        Instance.objects.update(mode_affectation="volontariat")
        self.assertEqual(self.proposer(), 404)
        self.client.force_login(self.responsable)
        self.deposer()
        self.client.force_login(self.enfant)
        self.assertEqual(self.proposer(), 302)

    def test_accepter_un_volontaire_sans_autorisation_refuse(self):
        Candidature.objects.create(office=self.office, fonction=self.poste.fonction, personne=self.enfant)
        candidature = Candidature.objects.get()
        reponse = self.client.post(reverse("candidature_traiter", args=[candidature.pk]), {"reponse": "oui"})
        self.assertEqual(reponse.status_code, 302)
        self.poste.refresh_from_db()
        self.assertIsNone(self.poste.personne)

    def test_reservation_d_orgue_bloquee(self):
        orgue = Orgue.objects.create(nom="Grand orgue", lieu=Lieu.objects.create(nom="Église"))
        debut = now() + timedelta(days=2)
        with self.assertRaises(ValidationError):
            Reservation(orgue=orgue, debut=debut, fin=debut + timedelta(hours=1), personne=self.enfant).clean()

    def test_depot_controle_et_ouverture_journalisee(self):
        self.assertEqual(self.deposer(contenu=b"MZ pas un pdf").status_code, 200)
        self.assertFalse(Autorisation.objects.exists())
        self.assertEqual(self.deposer(nom="a.exe", contenu=PDF).status_code, 200)
        self.assertEqual(self.deposer().status_code, 302)
        a = Autorisation.objects.get()
        self.assertIsNone(motif_blocage(self.enfant))
        self.affecter(self.enfant)
        self.assertEqual(self.poste.personne, self.enfant)
        reponse = self.client.get(reverse("autorisation_ouvrir", args=[a.pk]))
        self.assertEqual(b"".join(reponse.streaming_content), PDF)
        self.assertEqual(reponse["Cache-Control"], "no-store")
        entree = Journal.objects.filter(action="Autorisation de mineur ouverte").get()
        self.assertNotIn("Parent", entree.cible + entree.detail)
        self.assertNotIn(self.enfant.nom, entree.cible + entree.detail)

    def test_remplacer_le_document_efface_l_ancien(self):
        self.deposer()
        a = Autorisation.objects.get()
        ancien = a.fichier.name
        stockage = a.fichier.storage
        self.assertTrue(stockage.exists(ancien))
        with self.captureOnCommitCallbacks() as fins:
            self.assertEqual(self.deposer().status_code, 302)
        self.assertTrue(stockage.exists(ancien))  # gardé tant que l'enregistrement peut encore échouer
        for fin in fins:
            fin()
        a.refresh_from_db()
        self.assertNotEqual(a.fichier.name, ancien)
        self.assertFalse(stockage.exists(ancien))

    def test_retrait_efface_le_document_a_la_fin(self):
        self.deposer()
        fichier = Autorisation.objects.get().fichier
        with self.captureOnCommitCallbacks() as fins:
            self.client.post(reverse("autorisation_retirer_compte", args=[self.enfant.pk]))
        self.assertTrue(fichier.storage.exists(fichier.name))
        for fin in fins:
            fin()
        self.assertFalse(fichier.storage.exists(fichier.name))

    def test_document_perdu_a_redeposer(self):
        self.deposer()
        fichier = Autorisation.objects.get().fichier
        fichier.storage.delete(fichier.name)
        donnees_ = {"responsable": "Parent", "contact": "p@exemple.org", "signee_le": localdate().isoformat()}
        self.assertContains(self.client.post(reverse("autorisation_compte", args=[self.enfant.pk]), donnees_), "Joignez le document signé.")

    def test_document_demande_un_droit_a_part(self):
        self.deposer()
        a = Autorisation.objects.get()
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(reverse("autorisation_ouvrir", args=[a.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("autorisation_retirer_compte", args=[self.enfant.pk])).status_code, 403)

    def test_retrait_alerte_et_bloque(self):
        Utilisateur = type(self.ana)
        Utilisateur.objects.filter(pk=self.bob.pk).update(is_superuser=True)
        self.deposer()
        self.affecter(self.enfant)
        self.client.post(reverse("autorisation_retirer_compte", args=[self.enfant.pk]))
        a = Autorisation.objects.get()
        self.assertFalse(a.fichier)
        self.assertIn("retirée", motif_blocage(self.enfant))
        self.assertTrue(Notification.objects.filter(destinataire=self.bob, texte__contains="autorisation est retirée").exists())
        self.assertEqual(self.client.post(reverse("autorisation_retirer_compte", args=[self.enfant.pk])).status_code, 404)

    def test_majeur_plus_de_blocage_et_document_efface(self):
        self.deposer()
        type(self.enfant).objects.filter(pk=self.enfant.pk).update(majeur_le=localdate())
        self.enfant.refresh_from_db()
        self.assertIsNone(motif_blocage(self.enfant))
        from .effacement import devenus_majeurs, effacer_autorisations

        self.assertEqual(effacer_autorisations(devenus_majeurs(donnees.now())), 1)
        self.assertFalse(Autorisation.objects.exists())

    def test_exterieur_et_depart_et_export(self):
        passage = Exterieur.objects.create(nom="Petit", mineur=True, majeur_le=localdate() + timedelta(days=30))
        passage.competences.add(self.poste.fonction)
        self.assertEqual(self.deposer(passage, "exterieur").status_code, 302)
        a = Autorisation.objects.get(exterieur=passage)
        chemin = a.fichier.path
        sortie = exporter(passage)
        self.assertIn("Parent", sortie)
        self.assertNotIn("autorisations/", sortie)
        with self.captureOnCommitCallbacks(execute=True):
            anonymiser(passage)
        self.assertFalse(Autorisation.objects.exists())
        import os

        self.assertFalse(os.path.exists(chemin))

    def test_champs_fiche_selon_reglage(self):
        self.client.force_login(self.responsable)
        adresse = reverse("utilisateur_modifier", args=[self.bob.pk])
        self.assertNotContains(self.client.get(adresse), "majeur_le")
        Instance.objects.update(mineurs_nominatifs=True)
        self.assertContains(self.client.get(adresse), "majeur_le")
        reponse = self.client.post(adresse, {"prenom": "bob", "nom": "Test", "email": self.bob.email, "couleur": self.bob.couleur, "mineur": "on"})
        self.assertContains(reponse, "date de ses 18 ans")  # date exigée

    def test_retrait_desaffecte_seulement_avec_le_reglage_et_pas_le_passe(self):
        type(self.ana).objects.filter(pk=self.bob.pk).update(is_superuser=True)
        orgue = Orgue.objects.create(nom="Grand orgue", lieu=Lieu.objects.create(nom="Église"))
        creneau = lambda jours: Reservation.objects.create(
            orgue=orgue, debut=now() + timedelta(days=jours), fin=now() + timedelta(days=jours, hours=1), personne=self.enfant
        )
        passee, future = creneau(-3), creneau(3)
        retirer = reverse("autorisation_retirer_compte", args=[self.enfant.pk])
        self.deposer()
        self.affecter(self.enfant)
        Candidature.objects.create(office=self.office, fonction=self.poste.fonction, personne=self.enfant)
        self.client.post(retirer)  # réglage éteint : rien ne part
        self.poste.refresh_from_db()
        self.assertEqual(self.poste.personne, self.enfant)
        self.assertTrue(Candidature.objects.exists())
        self.assertEqual(Reservation.objects.count(), 2)

        Instance.objects.update(mineurs_desaffecter=True)
        self.deposer()
        self.client.post(retirer)
        self.poste.refresh_from_db()
        self.assertIsNone(self.poste.personne)
        self.assertFalse(Candidature.objects.exists())
        self.assertEqual(list(Reservation.objects.all()), [passee])
        for extrait in ("n'est plus affecté", "candidature de", "réservation d'orgue de"):
            self.assertTrue(Notification.objects.filter(destinataire=self.bob, texte__contains=extrait).exists(), extrait)
