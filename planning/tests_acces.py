import re
from datetime import timedelta

from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils.timezone import now

from socle.models import Instance, Lieu, Utilisateur

from .ics import echapper, plier
from .acces import creer
from .models import Candidature, Exterieur, Lien, Office
from .tests import AffectationBase


class ExterieurTests(AffectationBase):
    def setUp(self):
        super().setUp()
        self.passage = Exterieur.objects.create(nom="De passage", email="passage@exemple.org")
        self.passage.competences.add(self.poste.fonction)
        self.affecter(self.passage)

    def generer(self, **champs):
        return self.client.post(reverse("exterieur_lien", args=[self.passage.pk]), champs)

    def ouvrir(self, adresse):
        self.client.logout()
        reponse = self.client.get(adresse)
        self.entrer(self.responsable)
        return reponse

    def test_voit_le_reste_de_l_equipe(self):
        autre = self.office.poste_set.exclude(pk=self.poste.pk).first() or self.office.poste_set.create(fonction=self.poste.fonction)
        autre.affecter(self.ana)
        page = self.ouvrir(self.generer().context["lien"])
        self.assertContains(page, "Avec vous")
        self.assertContains(page, "ana Test")
        self.assertNotContains(page, self.ana.email)

    def test_ne_voit_que_ses_offices_publies(self):
        self.creer("2100-03-14")  # brouillon où il n'est pas
        brouillon = Office.objects.latest("pk")
        brouillon.poste_set.filter(fonction=self.poste.fonction).update(exterieur=self.passage)
        autre = Office.objects.create(
            type=self.messe, titre="Réunion privée", debut=self.office.debut, fin=self.office.fin, publie=True
        )
        autre.poste_set.create(fonction=self.poste.fonction, personne=self.ana, confirme=True)
        page = self.ouvrir(self.generer().context["lien"])
        self.assertEqual([o.pk for o in page.context["offices"]], [self.office.pk])
        self.assertContains(page, "Organiste")
        self.assertNotContains(page, "Réunion privée")
        self.assertNotContains(page, "ana Test")
        self.assertIn("no-store", page["Cache-Control"])

    def test_remplacer_revoquer_expirer(self):
        ancien = self.generer().context["lien"]
        nouveau = self.generer().context["lien"]
        self.assertEqual(self.ouvrir(ancien).status_code, 404)
        self.assertEqual(self.ouvrir(nouveau).status_code, 200)
        self.assertNotIn(nouveau.rstrip("/").split("/")[-1], str(Lien.objects.values()))
        Lien.objects.update(expire=now() - timedelta(seconds=1))
        self.assertContains(self.ouvrir(nouveau), "plus valable", status_code=404)
        self.assertContains(self.client.get(reverse("exterieurs")), "expiré")
        nouveau = self.generer().context["lien"]
        self.client.post(reverse("exterieur_revoquer", args=[self.passage.pk]))
        self.assertEqual(self.ouvrir(nouveau).status_code, 404)

    def test_duree_reglable(self):
        Instance.objects.update(validite_liens=10)
        self.generer()
        self.assertAlmostEqual(Lien.objects.get().expire, now() + timedelta(days=10), delta=timedelta(minutes=1))

    @override_settings(EMAIL_HOST="smtp.exemple.org")
    def test_envoyer_le_lien_affiche(self):
        contexte = self.generer().context
        self.generer(jeton=contexte["jeton"], envoyer="1")
        self.assertEqual(mail.outbox[0].to, [self.passage.email])
        self.assertIn(contexte["lien"], mail.outbox[0].body)
        self.assertEqual(self.ouvrir(contexte["lien"]).status_code, 200)

    def test_un_lien_n_ouvre_pas_l_agenda(self):
        jeton = self.generer().context["jeton"]
        self.assertEqual(self.ouvrir(reverse("agenda", args=[jeton])).status_code, 404)


class AgendaTests(AffectationBase):
    def abonner(self, compte, nature="personnel"):
        self.entrer(compte)
        return self.client.post(reverse("abonnement"), {"nature": nature}).context["adresse"]

    def lire(self, adresse):
        self.client.logout()
        reponse = self.client.get(adresse)
        if reponse.status_code != 200:
            return None
        return re.sub("\r\n ", "", reponse.content.decode())

    def test_personnel_et_complet(self):
        lieu = Lieu.objects.create(nom="Chapelle", adresse="1, rue Haute")
        Office.objects.update(lieu=lieu, note="Répéter;\nà 10 h")
        self.affecter(self.ana)
        self.creer("2100-03-14")
        self.creer("2100-03-21")
        Office.objects.filter(debut__day=14).update(publie=True)  # le 21 reste en brouillon
        perso, complet = self.lire(self.abonner(self.ana)), self.lire(self.abonner(self.ana, "complet"))
        self.assertEqual((perso.count("BEGIN:VEVENT"), complet.count("BEGIN:VEVENT")), (1, 2))
        for attendu in (
            "DTSTART:21000307T093000Z\r\n",
            "SUMMARY:Messe\r\n",
            "LOCATION:Chapelle\\, 1\\, rue Haute\r\n",
            "DESCRIPTION:Organiste\\n4e dimanche de Carême\\nRépéter\\;\\nà 10 h\r\n",
            "STATUS:CONFIRMED\r\n",
        ):
            self.assertIn(attendu, perso)

    def test_a_confirmer_puis_annule(self):
        self.mode("confirmer")
        self.affecter(self.ana)
        adresse = self.abonner(self.ana)
        self.assertIn("STATUS:TENTATIVE", self.lire(adresse))
        Office.objects.update(annule=True)
        self.assertIn("SUMMARY:Annulé : Messe\r\n", self.lire(adresse))

    def test_acces_coupe(self):
        perso, complet = self.abonner(self.ana), self.abonner(self.ana, "complet")
        self.ana.user_permissions.clear()
        self.assertIsNotNone(self.lire(perso))
        self.assertIsNone(self.lire(complet))  # plus le droit de voir le planning
        Utilisateur.objects.filter(pk=self.ana.pk).update(is_active=False)
        self.assertIsNone(self.lire(perso))

    def test_supprimer_le_lien(self):
        adresse = self.abonner(self.ana)
        self.client.post(reverse("abonnement"), {"nature": "personnel", "revoquer": "1"})
        self.assertIsNone(self.lire(adresse))

    def test_complet_exige_le_droit(self):
        self.assertIsNone(self.abonner(self.compte("x@exemple.org"), "complet"))
        self.assertFalse(Lien.objects.exists())

    def test_format(self):
        self.assertEqual(echapper("a\\b;c,d\r\ne"), "a\\\\b\\;c\\,d\\ne")
        ligne = "DESCRIPTION:" + "é" * 200
        morceaux = plier(ligne).split("\r\n")
        self.assertTrue(all(len(m.encode()) <= 75 for m in morceaux))
        self.assertEqual("".join([morceaux[0], *(m[1:] for m in morceaux[1:])]), ligne)


class ExterieurSeProposeTests(AffectationBase):
    def setUp(self):
        super().setUp()
        self.mode("volontariat")
        self.passage = Exterieur.objects.create(nom="De passage", email="passage@exemple.org")
        self.passage.competences.add(self.poste.fonction)
        self.jeton = creer(Lien.Nature.EXTERIEUR, exterieur=self.passage)
        self.client.logout()

    def proposer_ext(self, valeur="1"):
        return self.client.post(reverse("acces_proposer", args=[self.jeton, self.poste.pk]), {"propose": valeur}).status_code

    def test_eteint_par_defaut_il_ne_peut_pas(self):
        self.assertEqual(self.proposer_ext(), 404)
        self.assertNotContains(self.client.get(reverse("acces", args=[self.jeton])), "Me proposer")
        self.assertFalse(Candidature.objects.exists())

    def test_allume_il_peut_puis_se_retirer_et_le_responsable_l_accepte(self):
        Instance.objects.update(exterieurs_se_proposent=True)
        self.assertContains(self.client.get(reverse("acces", args=[self.jeton])), "Me proposer")
        self.assertEqual(self.proposer_ext(), 302)
        self.assertEqual(Candidature.objects.get().exterieur, self.passage)
        self.proposer_ext("0")
        self.assertFalse(Candidature.objects.exists())
        self.proposer_ext()
        self.entrer(self.responsable)
        self.client.post(reverse("candidature_traiter", args=[Candidature.objects.get().pk]), {"reponse": "oui"})
        self.poste.refresh_from_db()
        self.assertEqual(self.poste.exterieur, self.passage)
        self.assertFalse(Candidature.objects.exists())

    def test_sans_la_fonction_ou_sans_mode_volontariat_non(self):
        Instance.objects.update(exterieurs_se_proposent=True)
        self.passage.competences.clear()
        self.assertEqual(self.proposer_ext(), 404)
        self.passage.competences.add(self.poste.fonction)
        self.mode("office")
        self.assertEqual(self.proposer_ext(), 404)

    def test_accueil_ne_montre_que_les_postes_ou_la_personne_peut_postuler(self):
        self.ana.competences.clear()
        self.entrer(self.ana)
        self.assertNotContains(self.client.get(reverse("accueil")), "Organiste")
        self.ana.competences.add(self.poste.fonction)
        self.assertContains(self.client.get(reverse("accueil")), "Organiste")
        self.client.post(reverse("poste_proposer", args=[self.poste.pk]), {"propose": "1"})
        self.assertNotContains(self.client.get(reverse("accueil")), "Organiste")
