import json
import shutil
import tempfile
import zipfile
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest import mock, skipUnless
from urllib.parse import urlencode

from django.conf import settings
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import escape
from django.utils.timezone import localdate, localtime, make_aware, now
from fpdf import FPDF
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.annotations import FreeText, Link
from pypdf.generic import NameObject, RectangleObject, StreamObject, TextStringObject

from assistants.lecture import chercher_chants
from planning.liturgie import saison
from planning.acces import creer
from planning.tests import avec_mail, contenu_complet
from planning.models import Celebration, Exterieur, Fonction, Lien, Lieu, Office, TypeOffice
from socle.apps import MAITRE
from socle.droits import droits
from socle.forms import GARDE
from socle.models import Instance, Journal, Notification
from socle.tests import Base, permission

from . import export
from .apps import installer
from .devine import devinettes
from .forms import ChantForm
from planning.noms import simple

from .langues import LANGUES, PAR_NOM
from . import importation
from .livret import feuille, sur_une_page
from .models import Chant, ChantRecueil, Depot, Etiquette, Import, Lectures, Ligne, LigneType, Moment, Partition, Programme, ProgrammePdf, ProgrammeType, Recueil, RecueilPersonnalise, Reference, Temps, relever_scan
from .paroles import Mot, composer, ocr_possible, relever
from .pdf import assembler, pages
from .programme import LIGNES_MAX, Acces, depart, partition_commune
from .vues_maker import etats
from .views import RELEVES, poids
from .programme import jour_liturgique, temps_du_jour, voisins


def pdf(nom="chant.pdf", pages=1, mdp=None, largeur=595):
    """Un vrai PDF ; la largeur de ses pages permet de le reconnaître une fois assemblé."""
    ecrit, contenu = PdfWriter(), BytesIO()
    for _i in range(pages):
        ecrit.add_blank_page(largeur, 842)
    if mdp:
        ecrit.encrypt(mdp, algorithm="RC4-128")
    ecrit.write(contenu)
    return SimpleUploadedFile(nom, contenu.getvalue(), "application/pdf")


def abime():
    """PDF de trois pages dont la deuxième seule ne peut pas se copier."""
    ecrit, contenu = PdfWriter(), BytesIO()
    for n in range(3):
        flux = StreamObject()
        flux.set_data(b"q Q %% page%d" % n)
        ecrit.add_blank_page(300, 842)[NameObject("/Contents")] = ecrit._add_object(flux)
    ecrit.write(contenu)
    octets = contenu.getvalue()
    i = octets.index(b"endstream", octets.index(b"page1"))
    return octets[:i] + b"XXXXXXXXX" + octets[i + 9 :]


class RepertoireBase(Base):
    def setUp(self):
        super().setUp()
        dossier = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, dossier)
        fichiers = override_settings(MEDIA_ROOT=dossier)
        fichiers.enable()
        self.addCleanup(fichiers.disable)
        self.maitre = self.entrer(self.compte("maitre@exemple.org", modele=MAITRE))

    def lire(self, nom, /, *args, **parametres):
        return self.client.get(reverse(nom, args=args), parametres)

    def envoyer(self, nom, /, *args, **donnees):
        return self.client.post(reverse(nom, args=args), donnees)

    def traiter(self, partition, **donnees):
        return self.envoyer("partition_traiter", partition.pk, fichier=partition.fichier.name, **donnees)


class ChantTests(RepertoireBase):
    def setUp(self):
        super().setUp()
        self.entree, self.psaume = Moment.objects.get(nom="Entrée"), Moment.objects.get(nom="Psaume")
        self.avent = Temps.objects.get(saison="avent")
        self.chant = Chant.objects.create(titre="Préparez le chemin", auteur="Hélène Œuvrard", cote="E 13-95")
        self.chant.moments.add(self.entree)
        self.chant.temps.add(self.avent)

    def trouves(self, **parametres):
        return [c.titre for c in self.lire("chants", **parametres).context["page"]]

    def test_droits_de_depart(self):
        self.assertIn("repertoire.gerer_repertoire", droits(self.maitre))
        organiste = self.entrer(self.compte("o@exemple.org", modele="Organiste"))
        self.assertEqual({d for d in droits(organiste) if d.startswith("repertoire.")}, {"repertoire.voir_partitions"})
        self.assertEqual(self.lire("chant", self.chant.pk).status_code, 200)
        self.assertEqual(self.envoyer("chant_modifier", self.chant.pk, titre="Volé").status_code, 403)

    def test_recherche_et_filtres(self):
        Chant.objects.create(titre="Ancien", archive=True)
        Chant.objects.create(titre="Alléluia")
        for q in ("prepa", "CHEMIN helene", "oeuvrard", "13-95"):
            with self.subTest(q):
                self.assertEqual(self.trouves(q=q), ["Préparez le chemin"])
        self.assertEqual(self.trouves(q="chemin alleluia"), [])
        self.assertEqual(self.trouves(), ["Alléluia", "Préparez le chemin"])
        self.assertEqual(self.trouves(moment=self.entree.pk, season=self.avent.pk), ["Préparez le chemin"])
        self.assertEqual(self.trouves(moment=self.psaume.pk), [])
        self.assertEqual(self.trouves(archived=1), ["Ancien"])
        self.assertEqual(len(self.trouves(moment="x", season="9" * 30, page="z")), 2)

    def test_recherche_dans_les_notes(self):
        Chant.objects.create(titre="Kyrie", note="Messe des anges")
        self.assertEqual(self.trouves(q="anges"), ["Kyrie"])

    def test_homonymes_distingues_par_leur_reference(self):
        recueil = Recueil.objects.create(nom="Recueil d'essai", sigle="ABC")
        chants = [Chant.objects.create(titre="Kyrie") for _ in range(2)]
        for numero, chant in zip(("12", "34"), chants):
            Reference.objects.create(recueil=recueil, chant=chant, numero=numero)
        page = self.lire("chants_chercher", q="kyrie")
        for numero, chant in zip(("12", "34"), chants):
            self.assertContains(page, f'ABC {numero}</small><span class="sep"> · </span>Kyrie')
            self.assertContains(page, f"?song={chant.pk}")
        self.assertContains(page, "?new=kyrie")
        self.assertContains(self.lire("chant_choisir", song=chants[1].pk), 'ABC 34</small><span class="sep"> · </span>Kyrie')

    def test_langues_courantes_avant_le_plus(self):
        page = self.lire("chant_creer").content.decode()
        self.assertLess(page.index('value="Latin"'), page.index("<details"))
        self.assertGreater(page.index('value="Abkhaze"'), page.index("<details"))

    def test_messe_dans_le_titre_la_recherche_et_les_doublons(self):
        chant = Chant.objects.create(titre="Kyrie", messe="Messe du Jubilé 2025")
        self.assertEqual(str(chant), "Kyrie · Messe du Jubilé 2025")
        self.assertEqual(list(Chant.objects.chercher("kyrie jubile")), [chant])
        for messe, attendus in (("", [chant]), ("messe du jubile 2025", [chant]), ("Messe des anges", [])):
            self.assertEqual(list(Chant.objects.ressemblants("Kyrie", messe)), attendus, messe)
        formulaire = ChantForm()
        self.assertIn('<option value="Messe du Jubilé 2025">', str(formulaire["messe"]))

    def test_signale_un_titre_ressemblant(self):
        page = self.envoyer("chant_creer", titre="Preparez le chemin !")
        self.assertEqual(page.context["doublons"], [self.chant])
        self.assertEqual(Chant.objects.count(), 1)
        self.envoyer("chant_creer", titre="Preparez le chemin !", malgre="1")
        self.envoyer("chant_creer", titre="Magnificat", moments=[self.entree.pk])
        self.assertEqual(Chant.objects.count(), 3)
        self.assertEqual(Chant.objects.get(titre="Magnificat").moments.get(), self.entree)

    def test_refrain_et_couplets(self):
        donnees = {"titre": "Magnificat", "auteur": "Luc", "compositeur": "Bach", "auteur_couplets": "Ana", "compositeur_couplets": "Bob"}
        self.envoyer("chant_creer", **donnees, harmonisateur="Zoé", arrangeur="Max", arrangeur_couplets="Léa", couplets=["auteur", "arrangeur"])
        chant = Chant.objects.get(titre="Magnificat")
        noms = [("Texte du refrain", "Luc"), ("Texte des couplets", "Ana"), ("Compositeur", "Bach")]
        noms += [("Arrangeur du refrain", "Max"), ("Arrangeur des couplets", "Léa"), ("Harmonisation", "Zoé")]
        self.assertEqual([(str(r), n) for r, n in chant.credits], noms)
        self.assertEqual(chant.signature, "Luc / Ana / Bach / Max / Léa / Zoé")
        self.assertEqual(self.trouves(q="zoe"), ["Magnificat"])
        self.assertEqual(self.lire("chant_modifier", chant.pk).context["form"]["couplets"].value(), ["auteur", "arrangeur"])
        page = self.lire("chant", chant.pk)
        for vide in ("<dt>Harmonisation du", "<dt>Moments", "<dt>Temps", "<dt>Cote"):
            self.assertNotContains(page, vide)

    def test_structure_des_offices(self):
        for droits_donnes, entree, onglets in (
            (["gerer_repertoire"], "classement", False),
            (["gerer_repertoire", "gerer_types"], "types", True),
        ):
            self.entrer(self.compte(f"{entree}@exemple.org", *droits_donnes))
            page = self.client.get(reverse("classement"))
            noms = [e["nom"] for _titre, groupe in page.context["menu"] for e in groupe]
            self.assertEqual([n for n in noms if n in ("types", "classement")], [entree])
            self.assertEqual([e["nom"] for _titre, groupe in page.context["menu"] for e in groupe if e["ici"]], [entree])
            (self.assertContains if onglets else self.assertNotContains)(page, 'aria-label="Structure des offices"')

    def test_etiquette_messe_a_l_installation(self):
        moments = set(Etiquette.objects.get(nom="Messe").moment_set.values_list("nom", flat=True))
        self.assertEqual(len(moments), 16)
        self.assertLessEqual({"Entrée", "Aspersion", "Credo", "Notre Père"}, moments)
        self.assertNotIn("Magnificat", moments)

    def test_ranger_les_moments(self):
        a, b, c = (Moment.objects.create(nom=n) for n in "abc")  # à la fin, dans l'ordre de création
        self.assertEqual([m.nom for m in Moment.objects.all()][-3:], ["a", "b", "c"])
        avant = [m.pk for m in Moment.objects.all()]
        self.envoyer("moments_ranger", ordre=[c.pk, a.pk, "x", "999999"])
        self.assertEqual([m.pk for m in Moment.objects.all()], [c.pk, a.pk, *(pk for pk in avant if pk not in (a.pk, c.pk))])
        self.entrer(self.compte("v@exemple.org", "voir_partitions"))
        self.assertEqual(self.envoyer("moments_ranger", ordre=[b.pk]).status_code, 403)

    def test_etiquettes_des_moments(self):
        Etiquette.objects.all().delete()  # « Messe », créée à l'installation
        self.assertContains(self.client.get(reverse("moment_creer")), 'class="paire"')  # étiquettes côte à côte
        self.envoyer("moment_creer", nom="Cortège", etiquettes=[], nouvelles="messe, Procession, messe ")
        m = Moment.objects.get(nom="Cortège")
        self.assertEqual({e.nom for e in m.etiquettes.all()}, {"messe", "Procession"})
        self.envoyer("moment_modifier", m.pk, nom="Cortège", etiquettes=[m.etiquettes.get(nom="messe").pk], nouvelles="MESSE")
        self.assertEqual([e.nom for e in m.etiquettes.all()], ["messe"])  # réutilisée sans doublon, « Procession » sans moment disparaît
        self.assertEqual(Etiquette.objects.count(), 1)

    def test_programme_type_ordonne_et_copie(self):
        messe = TypeOffice.objects.get(nom="Messe")
        vepres = TypeOffice.objects.create(nom="Vêpres de test", duree=30)
        ProgrammeType.objects.create(type=vepres).remplacer(Moment.objects.filter(nom__in=["Hymne", "Psaume"]))
        avant = list(messe.programmetype.moments)
        self.assertEqual(avant[0].nom, "Entrée")
        ligne = messe.programmetype.lignetype_set.last()
        self.envoyer("type_programme_ranger", messe.pk, ordre=[ligne.pk])
        self.assertEqual(messe.programmetype.moments[0], ligne.moment)  # l'ordre du programme type n'est pas celui des moments
        self.assertEqual(Moment.objects.first().nom, "Entrée")
        self.envoyer("type_programme", messe.pk, action="retirer", ligne=ligne.pk)
        self.envoyer("type_programme", messe.pk, action="ajouter", moment=ligne.moment.pk)
        self.assertEqual(messe.programmetype.moments.last(), ligne.moment)
        self.envoyer("type_programme", messe.pk, action="copier", source=vepres.programmetype.pk)
        self.assertEqual(list(messe.programmetype.moments), list(vepres.programmetype.moments))
        self.assertEqual(self.lire("type_programme", messe.pk).status_code, 200)

    def test_archiver(self):
        for valeur, attendu in (("1", True), ("0", False)):
            self.envoyer("chant_archiver", self.chant.pk, archive=valeur)
            self.chant.refresh_from_db()
            self.assertEqual(self.chant.archive, attendu)

    def test_fusionner(self):
        double = Chant.objects.create(titre="Préparez", auteur="Autre", compositeur="Gouzes")
        double.moments.add(self.psaume)
        self.envoyer("chant_fusionner", double.pk, vers=self.chant.pk)
        self.assertEqual(Chant.objects.count(), 2)  # sans confirmation, rien
        self.envoyer("chant_fusionner", double.pk, vers=self.chant.pk, confirmer="on")
        garde = Chant.objects.get()
        self.assertEqual((garde.pk, garde.auteur, garde.compositeur), (self.chant.pk, "Hélène Œuvrard", "Gouzes"))
        self.assertEqual(set(garde.moments.all()), {self.entree, self.psaume})

    def test_fusion_garde_toute_l_annee(self):
        libre = Chant.objects.create(titre="Toute l'année")
        self.envoyer("chant_fusionner", self.chant.pk, vers=libre.pk, confirmer="on")
        self.assertEqual(Chant.objects.get().temps.count(), 0)

    def test_supprimer_epargne_les_partitions_des_autres(self):
        autre = self.compte("b@exemple.org")
        Partition.objects.create(chant=self.chant, pages=1, fichier="x.pdf", proprietaire=autre, etat="personnelle")
        self.assertRedirects(self.envoyer("chant_supprimer", self.chant.pk), reverse("chant", args=[self.chant.pk]))
        Partition.objects.update(proprietaire=self.maitre)
        self.envoyer("chant_supprimer", self.chant.pk)
        self.assertFalse(Chant.objects.exists())


class ExportTests(RepertoireBase):
    def test_filtres_et_zip(self):
        recueil = Recueil.objects.create(nom="Recueil", sigle="ABC", fichier=pdf("r.pdf", 3), pages=3)
        chant = Chant.objects.create(titre="Retenu", langue="Grec, Latin", auteur="Éloi")
        chant.moments.add(Moment.objects.get(nom="Acclamation de l'Évangile"))
        Reference.objects.create(recueil=recueil, chant=chant, numero="1", premiere=1, derniere=2)
        Partition.objects.create(chant=chant, fichier=pdf(), pages=1)
        Partition.objects.create(chant=chant, fichier=pdf(), pages=1, etat=Partition.Etat.PERSONNELLE, proprietaire=self.maitre)
        Chant.objects.create(titre="Autre", langue="Grec ancien")
        filtres = {"langues": ["Grec"], "auteur": "eloi", "partitions": "avec", "recueils": [recueil.pk]}
        self.assertContains(self.lire("repertoire_exporter"), "2 chants à exporter")
        self.assertContains(self.lire("repertoire_exporter", **filtres), "1 chant à exporter")

        reponse = self.lire("repertoire_exporter", download=1, **filtres)
        with zipfile.ZipFile(BytesIO(b"".join(reponse.streaming_content))) as archive:
            manifeste = json.loads(archive.read("export.json"))
            fiche = manifeste["chants"][0]
            joints = {manifeste["recueils"][0]["fichier"], *(p["fichier"] for p in fiche["partitions"] if p["fichier"])}
            self.assertEqual(set(archive.namelist()), joints | {"export.json"})
        self.assertEqual(fiche["titre"], "Retenu")
        self.assertEqual(sorted(p["reference"] is None for p in fiche["partitions"]), [False, True])  # pas la personnelle
        self.assertEqual({m["nom"] for m in manifeste["moments"]}, {"Acclamation de l'Évangile", "Psaume"})
        self.assertNotIn(self.maitre.email, json.dumps(manifeste))
        for limite, valeur in (("NOMBRE_MAX", 1), ("TAILLE_MAX", 10), ("MANIFESTE_MAX", 10)):
            with mock.patch.object(export, limite, valeur):
                self.assertContains(self.lire("repertoire_exporter", download=1), "Export trop gros")

        self.entrer(self.compte("chantre@exemple.org", modele="Chantre"))
        self.assertEqual(self.lire("repertoire_exporter").status_code, 403)


    def test_archives_au_choix(self):
        Chant.objects.create(titre="Actif")
        Chant.objects.create(titre="Rangé", archive=True)
        for options, attendus in (({}, {"Actif"}), ({"archives": "avec"}, {"Actif", "Rangé"})):
            reponse = self.lire("repertoire_exporter", download=1, **options)
            with zipfile.ZipFile(BytesIO(b"".join(reponse.streaming_content))) as archive:
                self.assertEqual({c["titre"] for c in json.loads(archive.read("export.json"))["chants"]}, attendus)


class ImportTests(RepertoireBase):
    def setUp(self):
        super().setUp()
        self.fonction = Fonction.objects.first()
        self.recueil = Recueil.objects.create(nom="Recueil", sigle="ABC", fichier=pdf("r.pdf", 3, largeur=400), pages=3)
        moment = Moment.objects.create(nom="Fraction", partage=Moment.objects.get(nom="Psaume"))
        moment.etiquettes.add(Etiquette.objects.create(nom="Rare"))
        temps = Temps.objects.create(nom="Rogations")
        self.chant = Chant.objects.create(titre="Venu d'ailleurs", compositeur="Éloi", paroles="La la", langue="Latin", note="Doux")
        self.chant.moments.add(moment)
        self.chant.temps.add(temps)
        Reference.objects.create(recueil=self.recueil, chant=self.chant, numero="7", premiere=2, derniere=3)
        Partition.objects.create(chant=self.chant, fichier=pdf(), pages=1, libelle="Orgue").fonctions.add(self.fonction)
        self.autre = Chant.objects.create(titre="Second", paroles="x")
        self.zip = b"".join(self.lire("repertoire_exporter", download=1).streaming_content)

    def vider(self):
        with self.captureOnCommitCallbacks(execute=True):
            Chant.objects.all().delete()
            Recueil.objects.all().delete()
            Moment.objects.filter(nom="Fraction").delete()
            Temps.objects.filter(nom="Rogations").delete()
            Etiquette.objects.all().delete()

    def fichiers(self):
        return sorted(f.parent.name for f in Path(settings.MEDIA_ROOT).rglob("*") if f.is_file())

    def deposer(self, contenu=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.envoyer("repertoire_importer", fichier=SimpleUploadedFile("export.zip", contenu or self.zip))

    def importer(self, contenu=None):
        self.deposer(contenu)
        with self.captureOnCommitCallbacks(execute=True):
            self.envoyer("import", (objet := Import.objects.first()).pk)
        objet.refresh_from_db()
        return objet

    def supprimer(self, objet):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("import_supprimer", args=[objet.pk]), follow=True)

    def refaire(self, changer=lambda m: None, **joints):
        """Le même zip, au manifeste modifié ; `joints` : contenu d'autres PDF, par numéro (« f1 »)."""
        sortie = BytesIO()
        with zipfile.ZipFile(BytesIO(self.zip)) as avant, zipfile.ZipFile(sortie, "w") as apres:
            manifeste = json.loads(avant.read("export.json"))
            changer(manifeste)
            for nom in avant.namelist():
                if nom != "export.json":
                    apres.writestr(nom, joints.get(f"f{Path(nom).stem}") or avant.read(nom))
            apres.writestr("export.json", json.dumps(manifeste))
        return sortie.getvalue()

    def test_aller_retour_et_suppression(self):
        self.vider()
        self.assertEqual(self.fichiers(), [])
        page = self.client.get(self.deposer().url)
        self.assertContains(page, "2 chants à ajouter")
        self.assertContains(page, "Rogations")
        self.assertFalse(Chant.objects.exists())
        avant = Journal.objects.count()
        objet = self.importer()
        self.assertEqual(Import.objects.count(), 1)  # l'aperçu abandonné est remplacé
        self.assertEqual(Journal.objects.count(), avant + 1)
        chant = Chant.objects.get(titre="Venu d'ailleurs")
        self.assertEqual((chant.compositeur, chant.paroles, chant.langue, chant.note), ("Éloi", "La la", "Latin", "Doux"))
        moment = chant.moments.get()
        self.assertEqual((moment.nom, moment.partage.nom, moment.etiquettes.get().nom), ("Fraction", "Psaume", "Rare"))
        reference = chant.reference_set.get()
        self.assertEqual((str(reference), reference.premiere, reference.derniere, reference.recueil.pages), ("ABC 7", 2, 3, 3))
        self.assertEqual(chant.partition_set.count(), 2)
        self.assertEqual(chant.partition_set.get(libelle="Orgue").fonctions.get(), self.fonction)
        self.assertEqual(self.fichiers(), ["partitions", "recueils"])  # et plus le zip
        self.assertContains(self.lire("repertoire_importer"), "2 chants ajoutés")
        self.assertContains(self.lire("import", objet.pk), "Venu d&#x27;ailleurs")

        self.supprimer(objet)
        for modele in (Chant, Recueil, Import, Etiquette):
            self.assertFalse(modele.objects.exists())
        self.assertFalse(Moment.objects.filter(nom="Fraction").exists() or Temps.objects.filter(nom="Rogations").exists())
        self.assertTrue(Moment.objects.filter(nom="Psaume").exists())
        self.assertEqual(self.fichiers(), [])

    def test_rien_d_existant_modifie(self):
        etat = lambda: [list(m.objects.order_by("pk").values()) for m in (Chant, Reference, Partition, Recueil, Moment, Temps)]  # noqa: E731
        avant, fichiers = etat(), self.fichiers()
        self.assertContains(self.client.get(self.deposer().url), "2 chants déjà présents")
        self.assertEqual(self.importer().nombre, 0)
        self.assertEqual((etat(), self.fichiers()), (avant, fichiers))
        # Complété ici : reconnu à son numéro. Homonyme d'un autre compositeur : ajouté à côté.
        Chant.objects.filter(pk=self.chant.pk).update(auteur="Ajouté ici")
        self.assertEqual(self.importer().nombre, 0)
        Chant.objects.filter(pk=self.chant.pk).update(compositeur="Un autre")
        self.assertContains(self.client.get(self.deposer().url), "Un autre chant a déjà ce titre")
        self.assertEqual(self.importer().nombre, 1)
        self.assertEqual(Chant.objects.get(pk=self.chant.pk).compositeur, "Un autre")

    def test_recueil_d_ici_au_pdf_different(self):
        self.vider()
        ici = Recueil.objects.create(nom="Le même", sigle="ABC", fichier=pdf("r.pdf", 1), pages=1)
        objet = self.importer()
        reference = Reference.objects.get()
        self.assertEqual((reference.recueil, reference.premiere), (ici, None))
        extrait = Partition.objects.get(libelle="ABC 7")
        self.assertEqual([p.mediabox.width for p in PdfReader(extrait.fichier.open()).pages], [400, 400])
        self.supprimer(objet)
        self.assertEqual(list(Recueil.objects.all()), [ici])

    def test_couverture_exportee_et_reimportee(self):
        image = BytesIO()
        Image.new("RGB", (30, 40), "red").save(image, "JPEG")
        self.recueil.image.save("c.jpg", ContentFile(image.getvalue()))
        contenu = b"".join(self.lire("repertoire_exporter", download=1).streaming_content)
        self.vider()
        self.importer(contenu)
        self.assertTrue(Recueil.objects.get().image.name.startswith("couvertures/"))

        with zipfile.ZipFile(BytesIO(contenu)) as source, zipfile.ZipFile(faux := BytesIO(), "w") as cible:
            for nom in source.namelist():
                cible.writestr(nom, b"pas une image" if nom.endswith(".jpg") else source.read(nom))
        self.vider()
        Import.objects.all().delete()
        self.importer(faux.getvalue())
        self.assertFalse(Recueil.objects.exists())

    def test_annexe(self):
        maitre = Recueil.objects.create(nom="Principal", sigle="PR")
        Recueil.objects.filter(pk=self.recueil.pk).update(annexe_de=maitre)
        self.zip = b"".join(self.lire("repertoire_exporter", download=1).streaming_content)
        self.vider()
        objet = self.importer()
        self.assertEqual(Recueil.objects.get(sigle="ABC").annexe_de, Recueil.objects.get(sigle="PR"))
        self.supprimer(objet)
        self.assertFalse(Recueil.objects.exists())
        # Le recueil principal d'ici est repris, sauf s'il est lui-même une annexe.
        ici = Recueil.objects.create(nom="D'ici", sigle="PR")
        self.supprimer(self.importer())
        self.assertEqual(list(Recueil.objects.all()), [ici])
        Recueil.objects.filter(pk=ici.pk).update(annexe_de=Recueil.objects.create(nom="Autre", sigle="AU"))
        self.importer()
        self.assertIsNone(Recueil.objects.get(sigle="ABC").annexe_de)

    def test_export_d_avant_les_annexes(self):
        self.zip = self.refaire(lambda m: [r.pop("annexe_de") for r in m["recueils"]])
        self.vider()
        self.importer()
        self.assertIsNone(Recueil.objects.get().annexe_de)

    def test_suppression_garde_utilises_et_modifies(self):
        self.vider()
        objet = self.importer()
        chant, second = Chant.objects.get(titre="Venu d'ailleurs"), Chant.objects.get(titre="Second")
        debut = now()
        office = Office.objects.create(type=TypeOffice.objects.first(), debut=debut, fin=debut + timedelta(hours=1))
        Ligne.objects.create(programme=Programme.objects.create(office=office), ordre=1, moment=Moment.objects.first(), chant=chant)
        self.assertContains(self.lire("import_supprimer", objet.pk), "1 chant sera supprimé")
        second.note = "Corrigé ici"
        second.save()
        reponse = self.supprimer(objet)
        self.assertContains(reponse, "« Second »")
        self.assertEqual(Chant.objects.count(), 2)
        self.assertEqual(chant.partition_set.count(), 2)
        self.assertTrue(Recueil.objects.exists() and chant.moments.exists() and chant.temps.exists())
        self.assertEqual(self.fichiers(), ["partitions", "recueils"])

    def test_zip_piege(self):
        self.vider()

        def cite_deux_fois(m):
            m["chants"] = [c for c in m["chants"] if c["titre"] != "Second"]
            m["chants"][0]["partitions"] *= 2

        def champ(liste, nom, valeur):
            return lambda m: m[liste][0].update({nom: valeur})

        bombe, commente, ailleurs = BytesIO(), BytesIO(self.zip), BytesIO()
        with zipfile.ZipFile(bombe, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("export.json", b" " * (importation.MANIFESTE_MAX + 1))
        with zipfile.ZipFile(commente, "a") as z:
            z.comment = b"x"
        with zipfile.ZipFile(ailleurs, "w", zipfile.ZIP_LZMA) as z:
            z.writestr("export.json", "{}")
        refuses = {
            "pas un zip": b"PK" * 100,
            "tronqué": self.zip[:-30],
            "commentaire": commente.getvalue(),
            "compression": ailleurs.getvalue(),
            "bombe": bombe.getvalue(),
            "PDF faux": self.refaire(f1=b"<html>"),
            "PDF absent": self.refaire(champ("recueils", "fichier", "../../etc/passwd")),
            "PDF répété": self.refaire(cite_deux_fois),
            "type": self.refaire(champ("chants", "titre", {"a": 1})),
            "caractère nul": self.refaire(champ("chants", "note", "a\0")),
            "demi-caractère": self.refaire(champ("chants", "note", "\ud800")),
            "renvoi": self.refaire(champ("chants", "moments", ["m99"])),
            "format": self.refaire(lambda m: m.update(format="autre")),
            "version": self.refaire(lambda m: m.update(version=2)),
        }
        for nom, contenu in refuses.items():
            with self.subTest(nom):
                self.assertTrue(self.deposer(contenu).context["form"].errors)
        with mock.patch.object(importation, "NOMBRE_MAX", 2):
            self.assertContains(self.deposer(), "trop gros")
        self.assertEqual((Import.objects.count(), self.fichiers()), (0, []))

        # Vus seulement à l'ajout : tout est annulé, fichiers déjà écrits compris.
        moments = Moment.objects.count()
        for nom, contenu in {
            "PDF abîmé": self.refaire(f2=abime()),
            "titre trop long": self.refaire(lambda m: m["chants"][-1].update(titre="x" * 201)),
            "pages": self.refaire(lambda m: [r.update(derniere=9) for c in m["chants"] for r in c["references"]]),
            "saison": self.refaire(champ("temps", "saison", "ete")),
        }.items():
            with self.subTest(nom):
                self.assertIsNone(self.importer(contenu).fait_le)
                self.assertFalse(Chant.objects.exists() or Recueil.objects.exists())
                self.assertEqual(Moment.objects.count(), moments)
                self.assertEqual(self.fichiers()[1:], [])  # le zip en attente

    def test_droit(self):
        objet = Import.objects.create(nom="x")
        self.entrer(self.compte("chantre@exemple.org", modele="Chantre"))
        for nom, args in (("repertoire_importer", []), ("import", [objet.pk]), ("import_supprimer", [objet.pk])):
            self.assertEqual(self.envoyer(nom, *args).status_code, 403)
        self.assertTrue(Import.objects.exists())


class FicheTests(RepertoireBase):
    def test_personnes_connues_et_langue(self):
        Chant.objects.create(titre="A", auteur="Zoé <b>", compositeur="Élie", arrangeur="Bach", langue="Vieux patois")
        page = self.lire("chant_creer")
        self.assertContains(page, '<datalist id="personnes"><option value="Bach"></option><option value="Élie"></option><option value="Zoé &lt;b&gt;">')
        self.assertContains(page, 'list="personnes"', 8)
        self.assertContains(self.envoyer("chant_creer", titre="Nouveau", langue=["Klingon"]), "Sélectionnez un choix valide")
        self.envoyer("chant_creer", titre="Nouveau", langue=["Latin", "Français"], arrangeur="Bach")
        nouveau = Chant.objects.get(titre="Nouveau")
        self.assertEqual((nouveau.langue, nouveau.arrangeur), ("Français, Latin", "Bach"))  # dans l'ordre de la liste
        self.assertEqual([c.titre for c in Chant.objects.chercher("bach").order_by("titre")], ["A", "Nouveau"])
        ancien = Chant.objects.get(titre="A")
        self.assertContains(self.lire("chant_modifier", ancien.pk), 'value="Vieux patois"')
        self.envoyer("chant_modifier", ancien.pk, titre="B", langue=["Vieux patois"])
        ancien.refresh_from_db()
        self.assertEqual((ancien.titre, ancien.langue), ("B", "Vieux patois"))

    def test_langues(self):
        self.assertEqual(len(PAR_NOM), len(LANGUES))
        self.assertLessEqual({"Latin", "Français", "Grec ancien", "Alsacien"}, set(LANGUES))
        self.assertNotIn("Plusieurs langues", LANGUES)
        self.assertEqual(LANGUES[:6], ["Français", "Italien", "Espagnol", "Anglais", "Allemand", "Néerlandais"])
        autres = LANGUES[9:]
        self.assertEqual(autres, sorted(autres, key=simple))

    def test_programme_type_a_le_bouton_retour(self):
        reponse = self.lire("type_programme", TypeOffice.objects.get(nom="Messe").pk)
        self.assertContains(reponse, "rond-retour")

    def test_devinettes_de_moment(self):
        trouve = devinettes([Moment(pk=1, nom="Kyrie"), Moment(pk=2, nom="Agneau de Dieu"), Moment(pk=3, nom="Alléluia")])
        self.assertEqual((trouve["kyrie"], trouve["agnus"], trouve["alleluia"]), (1, 2, 3))
        self.assertNotIn("gloria", trouve)  # pas de moment Gloria : rien à proposer
        self.assertContains(self.lire("chant_creer"), "data-devine=")
        self.assertNotContains(self.lire("chant_modifier", Chant.objects.create(titre="X").pk), "data-devine=")

    def test_moments_groupes_par_etiquette(self):
        a, b, c = (Moment.objects.create(nom=n) for n in ("Aaa", "Bbb", "Ccc"))
        Etiquette.objects.all().delete()  # « Messe », créée à l'installation
        messe = Etiquette.objects.create(nom="Messe")
        a.etiquettes.add(messe)
        c.etiquettes.add(messe)
        groupes = {str(e): [m.nom for m in ms] for e, ms in Moment.par_etiquette()}
        self.assertEqual(groupes["Messe"], ["Aaa", "Ccc"])
        self.assertIn("Bbb", groupes["None"])
        self.assertContains(self.lire("chants"), '<optgroup label="Messe">')

    def test_reference_devant_le_titre(self):
        recueil = Recueil.objects.create(nom="Grand recueil", sigle="GR")
        chant = Chant.objects.create(titre="Préparez le chemin")
        Reference.objects.create(recueil=recueil, numero="12", chant=chant)
        self.assertContains(self.lire("chants"), '<small class="doux ref">GR 12</small><span class="sep"> · </span>Préparez le chemin')

    def test_sans_partition(self):
        avec, sans, proposee = (Chant.objects.create(titre=t) for t in ("Avec", "Sans", "Proposée"))
        Partition.objects.create(chant=avec, pages=1, fichier="a.pdf")
        Partition.objects.create(chant=proposee, pages=1, fichier="b.pdf", proprietaire=self.maitre, etat="demandee")
        self.assertContains(self.lire("chants"), "Pas de partition disponible", 2)
        self.assertEqual([c.titre for c in self.lire("chants", missing="1").context["page"]], ["Proposée", "Sans"])


class ParolesTests(RepertoireBase):
    PROSE = "Hâte-toi, ô Marie, car le monde attend ta réponse dans la joie"

    def grave(self, *lignes):
        feuille = FPDF()
        feuille.add_page()
        feuille.set_font("Helvetica", size=10)
        for ligne in lignes:
            feuille.cell(0, 6, ligne, new_x="LMARGIN", new_y="NEXT")
        return SimpleUploadedFile("g.pdf", bytes(feuille.output()), "application/pdf")

    def paroles(self, chant):
        chant.refresh_from_db()
        return chant.paroles

    def page(self, *textes, taille=10):
        """Une page dont chaque texte est posé à sa place : (x, y, texte[, taille])."""
        feuille = FPDF()
        feuille.add_page()
        for x, y, texte, *grand in textes:
            feuille.set_font("Helvetica", size=grand[0] if grand else taille)
            feuille.text(x, y, texte)
        return SimpleUploadedFile("g.pdf", bytes(feuille.output()), "application/pdf")

    def lire_paroles(self, fichier, **options):
        return relever(lambda: PdfReader(fichier).pages, **options)

    def nettoyees(self, *lignes):
        """Lignes de texte hors portée, telles que le relevé les rend."""
        mots = [Mot(50 + 60 * n, 50 + 15 * y, 100 + 60 * n, 60 + 15 * y, t, 100) for y, ligne in enumerate(lignes) for n, t in enumerate(ligne.split())]
        return composer([(600, 800, mots)])

    def test_dechet_ndl(self):
        self.assertEqual(self.nettoyees("Ndl Zing met ons mee", "NDL De morgen is daar"), "Zing met ons mee\nDe morgen is daar")

    def test_dechet_clef(self):
        self.assertEqual(self.nettoyees("Le jardin &c vermeil", "du matin calme &c"), "Le jardin vermeil\ndu matin calme")

    def test_dechet_h_point(self):
        for dechet in ("h . ; h .", "h. ; h.", "h .;h .", "h . ;", "h ."):
            with self.subTest(dechet):
                self.assertEqual(self.nettoyees(f"Le jardin vermeil, {dechet}", "du matin calme"), "Le jardin vermeil,\ndu matin calme")

    def test_dechet_notation(self):
        for dechet in ("q q q h", "h q h", "q", "∑ ∑", "q q h ."):
            with self.subTest(dechet):
                self.assertEqual(self.nettoyees(f"Le jardin {dechet} vermeil {dechet}", "du matin calme"), "Le jardin vermeil\ndu matin calme")

    def test_dechet_accompagnement(self):
        self.assertEqual(self.nettoyees("Le jardin vermeil du matin", "ACCOMPAGNEMENT DES COUPLETS ,"), "Le jardin vermeil du matin")

    def test_mots_proches_des_dechets_conserves(self):
        texte = "Ah. Oh . le chant qui monte, h qui sait\nsans accompagnement des orgues"
        self.assertEqual(self.nettoyees(*texte.split("\n")), texte)

    def test_voix_a_droite(self):
        """Une ligne décrochée à droite ne compte pas pour un couplet : les couplets se suivent d'une portée à l'autre."""
        def ligne(y, x, texte):
            return [Mot(x + 40 * n, y, x + 40 * n + 30, y + 10, t, 100) for n, t in enumerate(texte.split())]

        premiere = [*ligne(100, 50, "Ma - ri - a"), *ligne(115, 50, "Ro - sa - ri - o"), *ligne(130, 50, "Pa - tri - a")]
        seconde = [*ligne(300, 50, "la - ta"), *ligne(315, 50, "to - tal"), *ligne(330, 50, "na - tal"), *ligne(345, 450, "- ve - nu -")]
        texte = composer([(600, 800, premiere + seconde)])
        self.assertIn("Maria\nlata", texte)
        self.assertIn("Patria\nnatal", texte)

    def test_mise_en_page(self):
        """Titre, crédit, accords et numéro de page écartés ; syllabes recollées ; une ligne superposée par couplet."""
        portees = []
        for y, fin in ((60, "1. Le  jar  -  din  ver  -  meil"), (90, "du ma  -  tin  cal  -  me")):
            suite = "2. La  ri  -  viè -" if y == 60 else "re du soir  ten  -  dre"
            portees += [(30, y - 8, "Do     Sol7     Fa"), (30, y, fin), (30, y + 4, suite)]
        fichier = self.page(
            (60, 20, "Chanson du verger", 22), (60, 28, "Texte : une personne inventée"),
            (30, 40, "Re  -  frain des pom  -  miers, Fais-nous chan  -  ter"), *portees, (100, 285, "- 18 -"),
        )
        self.assertEqual(
            self.lire_paroles(fichier),
            "Refrain des pommiers, Fais-nous chanter\n\n1. Le jardin vermeil\ndu matin calme\n\n2. La rivière du soir tendre",
        )

    def test_texte_seul_pris_tel_quel(self):
        fichier = self.page((30, 40, "Le vent - dit-on - se lève"), (30, 45, "sur la colline."), (30, 60, "Puis il se tait."))
        self.assertEqual(self.lire_paroles(fichier), "Le vent - dit-on - se lève\nsur la colline.\n\nPuis il se tait.")

    @skipUnless(ocr_possible(), "tesseract absent")
    def test_scan(self):
        image = Image.new("L", (1240, 1754), 255)
        dessin = ImageDraw.Draw(image)
        dessin.text((150, 300), "Les oiseaux chantent dans le jardin", font=ImageFont.load_default(size=40), fill=0)
        feuille = FPDF()
        feuille.add_page()
        feuille.image(image, x=0, y=0, w=210)
        fichier = SimpleUploadedFile("s.pdf", bytes(feuille.output()), "application/pdf")
        self.assertEqual(self.lire_paroles(fichier), "")
        self.assertIn("oiseaux chantent", self.lire_paroles(fichier, ocr=True))

    def test_releve_relu_avant_enregistrement(self):
        chant = Chant.objects.create(titre="Te rogamus")
        self.envoyer("chant_partition", chant.pk, fichier=self.grave(self.PROSE))
        Chant.objects.filter(pk=chant.pk).update(paroles="Saisies à la main")
        p = chant.partition_set.get()
        self.envoyer("chant_paroles", chant.pk, partition=p.pk)
        RELEVES[self.maitre.pk, chant.pk].result()
        page = self.lire("chant_paroles", chant.pk)
        self.assertContains(page, "Hâte-toi")
        self.assertContains(page, "Saisies à la main")
        self.assertEqual(self.paroles(chant), "Saisies à la main")
        self.envoyer("chant_paroles", chant.pk, paroles="Relues")
        self.assertEqual((self.paroles(chant), chant.paroles_relevees), ("Relues", False))
        self.client.force_login(self.compte("ana@exemple.org", modele="Chantre"))
        self.assertEqual(self.client.get(reverse("chant_paroles", args=[chant.pk])).status_code, 403)

    def test_releve_au_depot_et_jamais_ecrase(self):
        chant = Chant.objects.create(titre="Te rogamus")
        self.envoyer("chant_partition", chant.pk, fichier=pdf())  # sans texte, comme un PDF scanné
        self.assertEqual(self.paroles(chant), "")
        gravee = self.grave(self.PROSE, self.PROSE)
        self.envoyer("chant_partition", chant.pk, fichier=gravee)
        self.assertIn("Hâte-toi, ô Marie", self.paroles(chant))
        self.assertTrue(chant.paroles_relevees)
        self.assertContains(self.lire("chant", chant.pk), "à vérifier")
        self.envoyer("chant_modifier", chant.pk, titre="Te rogamus", paroles="Corrigées")
        self.envoyer("chant_partition", chant.pk, fichier=self.grave(self.PROSE, self.PROSE))
        self.assertEqual((self.paroles(chant), chant.paroles_relevees), ("Corrigées", False))

    def test_depot_en_lot_releve_apres_la_page(self):
        depot = Depot.objects.create(auteur=self.maitre, titre="Te rogamus", fichier=self.grave(self.PROSE, self.PROSE), pages=1)
        with mock.patch("repertoire.models.FILE") as file, self.captureOnCommitCallbacks(execute=True):
            self.envoyer("depots_ranger", **{f"titre_{depot.pk}": "Te rogamus"})
        chant = Chant.objects.get()
        self.assertEqual(self.paroles(chant), "")
        file.submit.assert_called_once_with(relever_scan, chant.partition_set.get().pk)
        with mock.patch("repertoire.models.connections"):  # celle du test reste ouverte
            relever_scan(chant.partition_set.get().pk)
        self.assertIn("Hâte-toi", self.paroles(chant))

    def test_partition_personnelle(self):
        """La fiche est commune : rien n'y entre d'une partition privée, avant sa publication."""
        chant = Chant.objects.create(titre="Te rogamus")
        p = Partition.objects.create(chant=chant, pages=1, fichier=self.grave(self.PROSE, self.PROSE), proprietaire=self.maitre, etat="demandee")
        self.assertEqual(self.paroles(chant), "")
        self.traiter(p, accepte="1")
        self.assertIn("Hâte-toi", self.paroles(chant))


class PartitionTests(RepertoireBase):
    def setUp(self):
        super().setUp()
        self.chant = Chant.objects.create(titre="Magnificat")
        self.ana = self.compte("ana@exemple.org", modele="Chantre")

    def fichiers(self):
        return list(Path(settings.MEDIA_ROOT).rglob("*.pdf"))

    def deposer(self, compte, fichier=None, **donnees):
        self.entrer(compte)
        donnees["fichier"] = fichier or pdf()
        self.reponse = self.envoyer("chant_partition", self.chant.pk, **donnees)
        return Partition.objects.order_by("pk").last()

    def test_deposer_lire_remplacer_supprimer(self):
        organiste = Fonction.objects.get(nom="Organiste")
        p = self.deposer(self.maitre, pdf(pages=3), libelle="Orgue", fonctions=[organiste.pk])
        self.assertEqual((p.etat, p.proprietaire, p.pages, list(p.fonctions.all())), ("publiee", None, 3, [organiste]))
        self.assertNotIn("chant", p.fichier.name)
        page = self.lire("partition", p.pk)
        self.assertEqual((page.status_code, page["Content-Type"]), (200, "application/pdf"))
        self.assertIn("private", page["Cache-Control"])
        self.assertIn("inline", page["Content-Disposition"])
        with self.captureOnCommitCallbacks(execute=True):
            self.envoyer("partition_modifier", p.pk, libelle="Grand orgue", fichier=pdf(pages=2))
        p.refresh_from_db()
        self.assertEqual((p.libelle, p.pages, len(self.fichiers())), ("Grand orgue", 2, 1))
        with self.captureOnCommitCallbacks(execute=True):
            self.envoyer("chant_supprimer", self.chant.pk)
        self.assertEqual(self.fichiers(), [])

    def test_fonction_supprimee_ou_transferee(self):
        harpe, orgue = Fonction.objects.create(nom="Harpiste"), Fonction.objects.get(nom="Organiste")
        p = self.deposer(self.maitre, fonctions=[harpe.pk])
        self.envoyer("fonction_supprimer", harpe.pk)
        self.assertEqual(list(p.fonctions.all()), [harpe])
        self.envoyer("fonction_transferer", harpe.pk, vers=orgue.pk, supprimer="on", confirmer="on")
        self.assertEqual(list(p.fonctions.all()), [orgue])
        self.assertFalse(Fonction.objects.filter(nom="Harpiste").exists())

    def test_refus(self):
        Instance.objects.update(taille_pdf=1)
        faux = SimpleUploadedFile("chant.pdf", b"<html>", "application/pdf")
        abime = SimpleUploadedFile("chant.pdf", b"%PDF-1.7 rien", "application/pdf")
        gros = SimpleUploadedFile("gros.pdf", pdf().read() + b" " * 1024 * 1024, "application/pdf")
        for fichier, texte in ((faux, "lisible"), (abime, "lisible"), (pdf(mdp="x"), "protégé"), (gros, "1 Mo")):
            with self.subTest(texte):
                self.assertIsNone(self.deposer(self.maitre, fichier))
                self.assertContains(self.reponse, texte)
        self.assertEqual(self.fichiers(), [])

    def test_personnelle_invisible_des_autres(self):
        p = self.deposer(self.ana)
        self.assertEqual((p.etat, p.proprietaire), ("personnelle", self.ana))
        self.assertEqual(self.lire("chant", self.chant.pk).context["miennes"], [p])
        self.entrer(self.maitre)  # même avec tous les droits du répertoire
        page = self.lire("chant", self.chant.pk)
        self.assertEqual(page.context["partitions"] + page.context["miennes"], [])
        for nom in ("partition", "partition_modifier", "partition_supprimer"):
            self.assertEqual(self.lire(nom, p.pk).status_code, 404)
        self.assertEqual(self.envoyer("partition_proposer", p.pk, propose="1").status_code, 404)
        self.traiter(p, accepte="1")  # rien n'a été demandé
        p.refresh_from_db()
        self.assertEqual(p.etat, "personnelle")

    def test_sans_droit_de_voir(self):
        p = self.deposer(self.maitre)
        self.entrer(self.compte("x@exemple.org"))
        self.assertEqual(self.lire("partition", p.pk).status_code, 404)
        self.assertEqual(self.envoyer("chant_partition", self.chant.pk, fichier=pdf()).status_code, 404)

    def test_proposer_puis_publier(self):
        p = self.deposer(self.ana)
        self.envoyer("partition_proposer", p.pk, propose="1")
        self.assertEqual(Notification.objects.get().destinataire, self.maitre)
        self.entrer(self.maitre)
        self.assertEqual(list(self.lire("demandes").context["demandes"]), [p])
        self.assertEqual(self.lire("partition", p.pk).status_code, 200)
        self.traiter(p, accepte="0", motif="Illisible")
        p.refresh_from_db()
        self.assertEqual(p.etat, "personnelle")
        self.assertIn("Illisible", Notification.objects.get(destinataire=self.ana).texte)
        self.entrer(self.ana)
        self.envoyer("partition_proposer", p.pk, propose="1")
        self.entrer(self.maitre)
        self.traiter(p, accepte="1")
        self.entrer(self.compte("bob@exemple.org", modele="Chantre"))
        self.assertEqual(self.lire("partition", p.pk).status_code, 200)
        self.entrer(self.ana)  # publiée, elle n'est plus à elle de la changer
        self.assertEqual(self.lire("partition_modifier", p.pk).status_code, 404)

    def test_changer_le_pdf_annule_la_demande(self):
        """Sinon, un fichier que personne n'a vu serait publié."""
        p = self.deposer(self.ana)
        self.envoyer("partition_proposer", p.pk, propose="1")
        self.envoyer("partition_modifier", p.pk, libelle="SATB")
        p.refresh_from_db()
        self.assertEqual(p.etat, "demandee")  # le PDF n'a pas changé
        self.envoyer("partition_modifier", p.pk, libelle="SATB", fichier=pdf(pages=2))
        ancien = p.fichier.name
        p.refresh_from_db()
        self.assertEqual(p.etat, "personnelle")
        self.envoyer("partition_proposer", p.pk, propose="1")
        self.entrer(self.maitre)
        reponse = self.envoyer("partition_traiter", p.pk, accepte="1", fichier=ancien)  # page ouverte avant le changement
        self.assertRedirects(reponse, reverse("demandes"))
        p.refresh_from_db()
        self.assertEqual(p.etat, "demandee")
        self.traiter(p, accepte="1")
        p.refresh_from_db()
        self.assertEqual(p.etat, "publiee")

    def test_envoi_suivi(self):
        """Avec la barre de progression, la page suivante est indiquée, pas suivie : les messages restent à afficher."""
        adresse = reverse("chant_partition", args=[self.chant.pk])
        reponse = self.client.post(adresse, {"fichier": pdf()}, headers={"X-Envoi": "1"})
        self.assertEqual((reponse.status_code, reponse["X-Suite"]), (200, reverse("chant", args=[self.chant.pk])))
        self.assertContains(self.client.get(reponse["X-Suite"]), "Partition enregistrée.")
        reponse = self.client.post(adresse, {"fichier": SimpleUploadedFile("a.pdf", b"non")}, headers={"X-Envoi": "1"})
        self.assertContains(reponse, "pas un PDF lisible")
        self.assertNotIn("X-Suite", reponse)


class GroupesTests(RepertoireBase):
    def groupes(self, nom, **parametres):
        return [(str(titre), [str(x) for x in membres]) for titre, membres in self.lire(nom, **parametres).context["groupes"]]

    def test_chants_groupes(self):
        Chant.objects.create(titre="B", langue="Latin, Français", messe="Messe des anges")
        Chant.objects.create(titre="A", langue="Latin")
        Chant.objects.create(titre="C")
        self.assertEqual(self.groupes("chants", group="language"), [("Français", ["B · Messe des anges"]), ("Latin", ["A", "B · Messe des anges"]), ("Sans langue", ["C"])])
        self.assertEqual(self.groupes("chants", group="mass"), [("Messe des anges", ["B · Messe des anges"]), ("Sans ordinaire de messe", ["A", "C"])])
        for groupe in ("moment", "season", "book"):
            self.assertEqual(len(self.groupes("chants", group=groupe)[0][1]), 3)
        self.assertContains(self.lire("chants", group="language"), "<h2>Latin</h2>")

    def test_filtre_et_groupe_sur_le_meme_critere(self):
        chant = Chant.objects.create(titre="A")
        for champ, parametre, modele in (("moments", "moment", Moment), ("temps", "season", Temps)):
            premier, second = modele.objects.all()[:2]
            getattr(chant, champ).set([premier, second])
            self.assertEqual(self.groupes("chants", group=parametre, **{parametre: second.pk}), [(str(second), ["A"])])

    def test_pagination_des_groupes(self):
        Chant.objects.bulk_create(Chant(titre=f"Chant {n:02}", langue="Latin, Français") for n in range(30))
        reponse = self.lire("chants", group="language", page=2)
        self.assertEqual((reponse.context["total"], reponse.context["page"].paginator.num_pages), (30, 2))
        self.assertEqual([(t, len(m)) for t, m in reponse.context["groupes"]], [("Latin", 10)])

    def test_recueils_tries_et_groupes(self):
        Recueil.objects.create(nom="Alpha", sigle="Z")
        beta = Recueil.objects.create(nom="Bêta", sigle="B", categorie="Carnets")
        Reference.objects.create(recueil=beta, chant=Chant.objects.create(titre="A"), numero="1")
        for tri in ("abbreviation", "count"):
            self.assertEqual(self.groupes("recueils", sort=tri), [("", ["Bêta", "Alpha"])])
        self.assertEqual(self.groupes("recueils", group="category"), [("Carnets", ["Bêta"]), ("Sans catégorie", ["Alpha"])])
        self.assertContains(self.lire("recueil_creer"), '<option value="Carnets">')
        beta.delete()
        self.assertNotContains(self.lire("recueil_creer"), "Carnets")

    def test_recueils_cherches_et_filtres(self):
        Recueil.objects.create(nom="Alpha", sigle="Z", fichier="absent.pdf", pages=1)
        Recueil.objects.create(nom="Bêta", sigle="B", categorie="Carnets")
        RecueilPersonnalise.objects.create(titre="Veillée")
        for parametres, attendus in (({"q": "beta"}, ["Bêta"]), ({"q": "z"}, ["Alpha"]), ({"category": "Carnets"}, ["Bêta"]), ({"scanned": "1"}, ["Alpha"])):
            with self.subTest(parametres):
                self.assertEqual(self.groupes("recueils", **parametres), [("", attendus)])
        self.assertContains(self.lire("recueils", q="rien"), "Aucun recueil ne correspond")
        self.assertEqual([str(r) for r in self.lire("recueils", q="veillee").context["perso"]], ["Veillée"])
        self.assertNotContains(self.lire("recueils", scanned="1"), "Veillée")

    def test_recueils_en_couvertures_ou_en_liste(self):
        Recueil.objects.create(nom="Alpha", sigle="Z")
        images, liste = self.lire("recueils"), self.lire("recueils", view="list")
        self.assertContains(images, 'class="rec-livres"')
        self.assertNotContains(liste, 'class="rec-livres"')
        self.assertContains(liste, "rec-mini")
        for page in (images, liste):
            self.assertContains(page, 'aria-label="Couvertures"')
            self.assertContains(page, 'aria-label="Liste"')


class RecueilPersonnaliseTests(RepertoireBase):
    def setUp(self):
        super().setUp()
        self.ave = Chant.objects.create(titre="Ave Maria")
        self.salve = Chant.objects.create(titre="Salve Regina")
        for libelle in ("Chœur", "Orgue"):
            self.envoyer("chant_partition", self.ave.pk, libelle=libelle, fichier=pdf())
        self.choeur, self.orgue = self.ave.partition_set.order_by("libelle")

    def creer(self):
        self.envoyer("recueil_perso_creer", titre="Veillée", lieu="Chapelle", date="2026-12-24", chant=[self.salve.pk, self.ave.pk], score=[self.orgue.pk])
        return RecueilPersonnalise.objects.get()

    def test_requetes_sans_rapport_avec_le_nombre_de_chants(self):
        url = reverse("recueil_perso_modifier", args=[self.creer().pk])
        n = self.requetes(url)
        for i in range(4):
            chant = Chant.objects.create(titre=f"Chant {i}")
            Recueil.objects.create(nom=f"R{i}", sigle=f"R{i}").reference_set.create(chant=chant, numero="1")
            ChantRecueil.objects.create(recueil=RecueilPersonnalise.objects.get(), ordre=10 + i, chant=chant)
        self.assertLessEqual(self.requetes(url), n + 1)  # les recueils des références, une fois

    def contenu(self, recueil):
        return [(x.chant.titre, [p.nom for p in x.partitions_choisies]) for x in recueil.lignes()]

    def test_composer(self):
        ligne = self.lire("recueil_perso_ligne", song=self.ave.pk)
        self.assertContains(ligne, f'value="{self.choeur.pk}" checked')
        self.assertNotContains(ligne, f'value="{self.orgue.pk}" checked')
        self.assertEqual(self.lire("recueil_perso_ligne", song=self.ave.pk, chant=self.ave.pk).status_code, 204)
        self.assertContains(self.lire("recueil_perso_chercher", q="salve", chant=self.salve.pk), "déjà ajouté")
        recueil = self.creer()
        self.assertEqual(self.contenu(recueil), [("Salve Regina", []), ("Ave Maria", ["Orgue"])])
        self.assertContains(self.lire("recueil_perso", recueil.pk), "Chapelle")
        self.assertContains(self.lire("recueils"), "Veillée")
        self.assertContains(self.lire("recueil_perso_modifier", recueil.pk), f'value="{self.orgue.pk}" checked')
        self.envoyer("recueil_perso_modifier", recueil.pk, titre="Veillée", chant=[self.ave.pk, self.salve.pk, self.ave.pk], score=[self.choeur.pk, self.orgue.pk])
        self.assertEqual(self.contenu(recueil), [("Ave Maria", ["Chœur", "Orgue"]), ("Salve Regina", [])])
        self.envoyer("chant_supprimer", self.salve.pk)
        self.assertTrue(Chant.objects.filter(pk=self.salve.pk).exists())
        self.ave.absorber(self.salve)
        self.assertEqual(self.contenu(recueil), [("Ave Maria", ["Chœur", "Orgue"])])
        self.envoyer("recueil_perso_supprimer", recueil.pk)
        self.assertFalse(RecueilPersonnalise.objects.exists())

    def test_import_garde_les_chants_des_recueils(self):
        self.creer()
        objet = Import.objects.create(nom="x", contenu={"chants": {str(pk): e for pk, e in importation.empreintes([self.ave.pk]).items()}})
        self.assertEqual(list(importation.defaire(objet)), [self.ave])

    def test_partition_personnelle_jamais_retenue(self):
        Partition.objects.filter(pk=self.orgue.pk).update(etat=Partition.Etat.PERSONNELLE, proprietaire=self.compte("autre@exemple.org"))
        self.assertEqual(self.contenu(self.creer()), [("Salve Regina", []), ("Ave Maria", [])])

    def test_trop_de_chants_refuse_sans_rien_perdre(self):
        recueil = self.creer()
        with mock.patch("repertoire.views.CHANTS_MAX", 1):
            page = self.envoyer("recueil_perso_modifier", recueil.pk, titre="Veillée", chant=[self.ave.pk, self.salve.pk])
        self.assertContains(page, "1 chants au plus")
        self.assertEqual([x["chant"] for x in page.context["lignes"]], [self.ave, self.salve])  # la saisie reste affichée
        self.assertEqual(self.contenu(recueil), [("Salve Regina", []), ("Ave Maria", ["Orgue"])])

    def test_droits(self):
        recueil = self.creer()
        self.client.logout()
        self.assertEqual(self.lire("recueil_perso", recueil.pk).status_code, 302)
        self.entrer(self.compte("lecteur@exemple.org", "voir_partitions"))
        self.assertEqual(self.lire("recueil_perso", recueil.pk).status_code, 200)
        for nom in ("recueil_perso_modifier", "recueil_perso_supprimer"):
            self.assertEqual(self.lire(nom, recueil.pk).status_code, 403)
        self.assertEqual(self.lire("recueil_perso_creer").status_code, 403)
        self.entrer(self.compte("sans@exemple.org"))
        self.assertEqual(self.lire("recueil_perso", recueil.pk).status_code, 403)


class RecueilTests(RepertoireBase):
    def setUp(self):
        super().setUp()
        self.envoyer("recueil_creer", nom="Chants notés", sigle="CN", fichier=pdf(pages=10))
        self.recueil = Recueil.objects.get()
        self.ave = Chant.objects.create(titre="Ave Maria")

    def ajouter(self, numero, nouveau="", **donnees):
        if nouveau:
            donnees |= {"nouveau": "1", "fiche-titre": nouveau}
        self.reponse = self.envoyer("recueil_sommaire", self.recueil.pk, **{"nature": "numero", "numero": numero} | donnees)

    def test_sommaire(self):
        self.ajouter("10", chant=self.ave.pk, premiere=4, derniere=6)
        self.ajouter("3", nouveau="Salve Regina", premiere=1)
        self.ajouter("2", nouveau="Regina cæli")
        self.assertEqual([r.numero for r in self.recueil.sommaire()], ["2", "3", "10"])
        self.assertEqual([c.titre for c in self.lire("chants", q="cn  10").context["page"]], ["Ave Maria"])
        self.assertContains(self.lire("chants_chercher", q="salve"), "Salve Regina")
        p = self.ave.partition_set.get()
        self.assertEqual((p.nom, p.pages, p.etat), ("CN 10", 3, "publiee"))
        contenu = b"".join(self.lire("partition", p.pk).streaming_content)
        self.assertEqual(len(PdfReader(BytesIO(contenu)).pages), 3)
        self.assertEqual(Chant.objects.get(titre="Regina cæli").partition_set.count(), 0)

    def test_creer_un_chant_avec_sa_fiche(self):
        page = self.lire("chant_choisir", new="Ave Marie")
        self.assertContains(page, 'name="fiche-titre" value="Ave Marie"')
        self.assertContains(page, "ressemble à un chant déjà présent")
        self.ajouter("4", nouveau="Salve Regina", **{"fiche-auteur": "Hermann", "fiche-langue": ["Klingon"]})
        self.assertContains(self.reponse, "Sélectionnez un choix valide")
        self.assertContains(self.reponse, 'value="Hermann"')  # la saisie reste
        self.assertFalse(Reference.objects.exists())
        self.ajouter("4", nouveau="Salve Regina", **{"fiche-auteur": "Hermann"})
        self.assertEqual(Reference.objects.get().chant.auteur, "Hermann")

    def test_choisir_un_chant_n_envoie_rien(self):
        self.assertContains(self.lire("chants_chercher", q="ave"), reverse("chant_choisir") + f"?song={self.ave.pk}")
        self.assertContains(self.lire("chant_choisir", song=self.ave.pk), f'name="chant" value="{self.ave.pk}"')
        self.assertContains(self.lire("chant_choisir"), 'type="search"')
        self.assertFalse(Reference.objects.exists())

    def fichiers(self):
        return sorted(f.name for f in Path(settings.MEDIA_ROOT, "couvertures").glob("*"))

    def couverture(self):
        reponse = self.lire("recueil_couverture", self.recueil.pk)
        return Image.open(BytesIO(b"".join(reponse.streaming_content))) if reponse.status_code == 200 else reponse.status_code

    def modifier(self, **donnees):
        with self.captureOnCommitCallbacks(execute=True):
            reponse = self.envoyer("recueil_modifier", self.recueil.pk, **{"nom": "Chants notés", "sigle": "CN"} | donnees)
        self.recueil.refresh_from_db()
        return reponse

    def photo(self, format="JPEG", taille=(1600, 1200)):
        contenu, exif = BytesIO(), Image.Exif()
        exif[0x010F] = "Appareil secret"
        Image.new("RGB", taille, "red").save(contenu, format, exif=exif)
        return SimpleUploadedFile("p.jpg", contenu.getvalue(), "image/jpeg")

    def test_couverture_du_pdf(self):
        self.assertContains(self.lire("recueil", self.recueil.pk), reverse("recueil_couverture", args=[self.recueil.pk]))
        image = self.couverture()
        self.assertEqual((image.format, max(image.size)), ("JPEG", 600))
        self.assertEqual(len(self.fichiers()), 1)
        with mock.patch("repertoire.pdf.lancer") as lancer:  # déjà faite
            etag = self.lire("recueil_couverture", self.recueil.pk)["ETag"]
        lancer.assert_not_called()
        self.assertEqual(self.client.get(reverse("recueil_couverture", args=[self.recueil.pk]), headers={"if-none-match": etag}).status_code, 304)
        ancienne = self.fichiers()
        with self.captureOnCommitCallbacks(execute=True):
            self.envoyer("recueil_pdf_remplacer", self.recueil.pk, fichier=pdf(pages=2, largeur=900))
        self.recueil.refresh_from_db()
        self.assertEqual(self.fichiers(), [])
        self.assertGreater(self.couverture().width, 500)
        self.assertNotEqual(self.fichiers(), ancienne)
        with self.captureOnCommitCallbacks(execute=True):
            self.recueil.delete()
        self.assertEqual(self.fichiers(), [])

    def test_couverture_impossible(self):
        Path(self.recueil.fichier.path).write_bytes(b"%PDF-1.4 abime")
        self.assertEqual(self.couverture(), 404)
        with mock.patch("repertoire.pdf.lancer") as lancer:  # pas repris à chaque affichage
            self.assertEqual(self.couverture(), 404)
        lancer.assert_not_called()
        Recueil.objects.update(fichier="")
        self.assertEqual(self.couverture(), 404)
        self.assertNotContains(self.lire("recueils"), reverse("recueil_couverture", args=[self.recueil.pk]))

    def test_image_de_couverture(self):
        self.modifier(image=self.photo())
        image = self.couverture()
        self.assertEqual((image.format, image.size, dict(image.getexif())), ("JPEG", (1000, 750), {}))
        premiere = self.fichiers()
        self.assertEqual(len(premiere), 1)
        self.modifier()  # gardée
        self.assertEqual(self.fichiers(), premiere)
        self.modifier(image=self.photo("PNG"))
        self.assertEqual(len(self.fichiers()), 1)
        self.assertNotEqual(self.fichiers(), premiere)
        self.modifier(sans_image="on")
        self.assertEqual((self.recueil.image.name, self.fichiers()), ("", []))
        self.assertEqual(max(self.couverture().size), 600)  # de nouveau la page 1

    def test_image_refusee(self):
        self.assertContains(self.modifier(image=SimpleUploadedFile("p.jpg", b"<svg onload='x'/>", "image/jpeg")), "pas une image lisible")
        with mock.patch("repertoire.forms.ChampCouverture.TAILLE", 0):
            self.assertContains(self.modifier(image=self.photo()), "dépasse 0 Mo")
        self.assertEqual((self.recueil.image.name, self.fichiers()), ("", []))

    def test_couverture_reservee(self):
        self.modifier(image=self.photo())
        self.entrer(self.compte("v@exemple.org", "voir_partitions"))
        self.assertEqual(self.lire("recueil_couverture", self.recueil.pk).status_code, 200)
        self.entrer(self.compte("rien@exemple.org"))
        self.assertEqual(self.lire("recueil_couverture", self.recueil.pk).status_code, 403)
        self.client.logout()
        self.assertEqual(self.lire("recueil_couverture", self.recueil.pk).status_code, 302)  # vers la connexion

    def test_annexes(self):
        self.envoyer("recueil_creer", nom="Contrechants", sigle="CC", annexe_de=self.recueil.pk)
        annexe = Recueil.objects.get(sigle="CC")
        self.assertEqual(annexe.annexe_de, self.recueil)
        for page in (self.lire("recueils"), self.lire("recueils", view="list")):
            self.assertNotContains(page, reverse("recueil", args=[annexe.pk]))
        self.assertContains(self.lire("recueil", self.recueil.pk), "Contrechants")
        self.assertContains(self.lire("recueil", annexe.pk), reverse("recueil", args=[self.recueil.pk]))
        # Un seul niveau
        self.envoyer("recueil_creer", nom="Sous-annexe", sigle="SA", annexe_de=annexe.pk)
        self.assertFalse(Recueil.objects.filter(sigle="SA").exists())
        autre = Recueil.objects.create(nom="Autre", sigle="AU")
        for vise in (autre, self.recueil):
            self.assertEqual(self.modifier(annexe_de=vise.pk).status_code, 200)
            self.assertIsNone(self.recueil.annexe_de)
        self.envoyer("recueil_supprimer", self.recueil.pk)
        annexe.refresh_from_db()
        self.assertIsNone(annexe.annexe_de)

    def test_celebrations(self):
        """Écrites librement, reconnues dans le calendrier, rangées selon l'année liturgique."""
        saisies = {
            "Fête de l'immaculée conception": "Immaculée Conception de la Vierge Marie",
            "3e dimanche du temps ordinaire, annee b": "3e dimanche du temps ordinaire, année B",
            "10e dimanche du temps ordinaire": "10e dimanche du temps ordinaire",
            "2e lundi de l'avent": "Lundi de la 2e semaine de l'Avent",
            "1er dimanche de carême": "1er dimanche de Carême",
            "Pentecôte": "Dimanche de la Pentecôte",
            "Noël": "Nativité du Seigneur",
            "Saint patron d'ici": "Saint patron d'ici",  # inconnue : gardée telle quelle
        }
        Celebration.objects.get_or_create(nom="Immaculée Conception de la Vierge Marie", defaults={"jour": 8, "mois": 12})
        for n, saisie in enumerate(saisies):
            self.ajouter("", nature="celebration", celebration=saisie, nouveau=f"Psaume {n}")
            self.assertEqual(self.reponse.status_code, 302, saisie)
        self.ajouter("5", nouveau="Numéroté")
        self.assertEqual(set(Reference.objects.filter(nature="celebration").values_list("numero", flat=True)), set(saisies.values()))
        self.assertEqual(
            [r.numero for r in self.recueil.sommaire()],
            [
                "5",
                "Lundi de la 2e semaine de l'Avent",
                "Nativité du Seigneur",
                "1er dimanche de Carême",
                "Dimanche de la Pentecôte",
                "3e dimanche du temps ordinaire, année B",
                "10e dimanche du temps ordinaire",
                "Immaculée Conception de la Vierge Marie",
                "Saint patron d'ici",
            ],
        )
        self.assertEqual(str(Reference.objects.get(numero__startswith="3e")), "CN, 3e dimanche du temps ordinaire, année B")
        for faux in ("Fête", "12 bis", "0", "1.5", ""):
            self.ajouter(faux, nouveau="X")
            self.assertEqual(list(self.reponse.context["form"].errors), ["numero"], faux)
        self.ajouter("12", nature="celebration", nouveau="X")
        self.assertContains(self.reponse, "Ce champ est obligatoire")
        self.assertFalse(Chant.objects.filter(titre="X").exists())

    def test_temps_deduit_de_la_celebration(self):
        Celebration.objects.get_or_create(nom="Immaculée Conception de la Vierge Marie", defaults={"jour": 8, "mois": 12})
        cas = {"3e dimanche du temps ordinaire": "ordinaire", "1er dimanche de carême": "careme", "Immaculée Conception": "avent", "Saint inconnu": None}
        for n, (saisie, attendu) in enumerate(cas.items()):
            autre = Temps.objects.exclude(saison=attendu or "").first()
            self.ajouter("", nature="celebration", celebration=saisie, nouveau=f"Cantique {n}", **{"fiche-temps": [autre.pk]})
            temps = Chant.objects.get(titre=f"Cantique {n}").temps.all()
            self.assertEqual({t.saison for t in temps}, {attendu} if attendu else set(), saisie)

    def test_refus(self):
        self.ajouter("1", chant=self.ave.pk, premiere=9, derniere=11)
        self.assertContains(self.reponse, "en compte 10")
        self.ajouter("1", nouveau="Jamais créé", premiere=5, derniere=4)
        self.ajouter("1")
        self.assertContains(self.reponse, "Cherchez le chant")
        self.assertEqual((Reference.objects.count(), Chant.objects.count()), (0, 1))
        self.ajouter("1", chant=self.ave.pk)
        self.ajouter("1", chant=self.ave.pk)
        self.assertContains(self.reponse, "déjà ce numéro")
        self.entrer(self.compte("o@exemple.org", modele="Organiste"))
        self.ajouter("3", chant=self.ave.pk)
        self.assertEqual((self.reponse.status_code, Reference.objects.count()), (403, 1))
        self.assertEqual(self.lire("recueil_sommaire", self.recueil.pk).status_code, 403)
        page = self.lire("recueil", self.recueil.pk)
        self.assertContains(page, "Ave Maria")
        self.assertNotContains(page, reverse("recueil_sommaire", args=[self.recueil.pk]))

    def test_changer_les_pages_et_le_pdf(self):
        self.ajouter("1", chant=self.ave.pk, premiere=8)
        reference = Reference.objects.get()
        ancien = self.recueil.fichier.name
        self.envoyer("recueil_modifier", self.recueil.pk, nom="CN", sigle="CN", fichier=pdf(pages=9))  # ignoré ici
        self.recueil.refresh_from_db()
        self.assertEqual((self.recueil.fichier.name, self.recueil.pages), (ancien, 10))
        self.assertContains(self.lire("recueil_pdf_remplacer", self.recueil.pk), "data-confirmer")
        court = self.envoyer("recueil_pdf_remplacer", self.recueil.pk, fichier=pdf(pages=5))
        self.assertContains(court, "jusqu&#x27;à la page 8")
        p = Partition.objects.get()
        self.envoyer("partition_modifier", p.pk, libelle="Voix")
        self.assertEqual(self.lire("partition_supprimer", p.pk).status_code, 404)  # par le sommaire seulement
        self.envoyer("reference_modifier", reference.pk, nature="numero", numero="1", premiere=2, derniere=3)
        p.refresh_from_db()
        self.assertEqual((p.pages, p.nom), (2, "Voix"))
        self.envoyer("reference_modifier", reference.pk, nature="numero", numero="1")
        self.assertFalse(Partition.objects.exists())

    def test_numero_deja_pris(self):
        self.ajouter("12", chant=self.ave.pk)
        self.ajouter("13", chant=self.ave.pk)
        autre = Reference.objects.get(numero="13")
        self.assertContains(self.envoyer("reference_modifier", autre.pk, nature="numero", numero="12"), "déjà ce numéro")
        self.assertEqual(self.envoyer("reference_modifier", autre.pk, nature="numero", numero="13").status_code, 302)

    def test_reference_libre(self):
        for texte in ("10 bis", "A 12", "Annexe"):
            self.ajouter("", nature="reference", reference=texte, chant=self.ave.pk)
            self.assertEqual(self.reponse.status_code, 302, texte)
        self.ajouter("10", chant=self.ave.pk)
        self.ajouter("11", chant=self.ave.pk)
        self.assertEqual([r.numero for r in self.recueil.sommaire()], ["10", "10 bis", "11", "A 12", "Annexe"])
        self.ajouter("", nature="reference", reference="10  bis", chant=self.ave.pk)
        self.assertContains(self.reponse, "déjà cette référence")
        self.ajouter("5", nature="reference", chant=self.ave.pk)
        self.assertEqual(list(self.reponse.context["form"].errors), ["reference"])
        bis = Reference.objects.get(numero="10 bis")
        self.assertContains(self.lire("reference_modifier", bis.pk), 'value="10 bis"', count=1)

    def test_fusionner_deux_fiches_de_meme_numero(self):
        """(pages de la fiche gardée, pages du double, première page attendue)"""
        for garde, double, attendue in ((None, 4, 4), (3, 4, 3), (3, None, 3), (None, None, None)):
            with self.subTest(garde=garde, double=double):
                a, b = (Chant.objects.create(titre=t) for t in "ab")
                for chant, page in ((a, garde), (b, double)):
                    Reference.objects.create(recueil=self.recueil, chant=chant, numero="7", premiere=page, derniere=page)
                programme = Programme.objects.create(office=self.office())
                ligne = Ligne.objects.create(programme=programme, ordre=0, chant=b, partition=b.partition_set.first())
                a.absorber(b)
                ligne.refresh_from_db()
                programme.refresh_from_db()
                self.assertEqual(a.reference_set.get().premiere, attendue)
                self.assertEqual((ligne.chant, programme.version), (a, 1))
                self.assertEqual(ligne.partition, a.partition_set.first() if double else None)

    def office(self):
        return Office.objects.create(type=TypeOffice.objects.get(nom="Messe"), debut=now(), fin=now() + timedelta(hours=1))

    def test_avertit_avant_de_retirer(self):
        self.ajouter("1", chant=self.ave.pk, premiere=2)
        reference = Reference.objects.get()
        self.assertNotContains(self.lire("reference_supprimer", reference.pk), "à venir")
        programme = Programme.objects.create(office=self.office())
        Ligne.objects.create(programme=programme, ordre=0, chant=self.ave, partition=reference.partition)
        self.assertContains(self.lire("reference_supprimer", reference.pk), "1 programme à venir")
        self.assertContains(self.lire("recueil_supprimer", self.recueil.pk), "1 programme à venir")

    def test_garde_la_derniere_partition_d_un_chant_deja_chante(self):
        self.ajouter("1", chant=self.ave.pk, premiere=2)
        reference, extrait = Reference.objects.get(), Partition.objects.get()
        office = self.office()
        Office.objects.filter(pk=office.pk).update(publie=True, debut=now() - timedelta(hours=3), fin=now() - timedelta(hours=2))
        programme = Programme.objects.create(office=office, publie=True)
        ligne = Ligne.objects.create(programme=programme, ordre=0, chant=self.ave, partition=extrait)
        suppressions = (("reference_supprimer", reference.pk), ("recueil_supprimer", self.recueil.pk))
        for nom, pk in suppressions:
            page = self.client.post(reverse(nom, args=[pk]), follow=True)
            self.assertContains(page, "Déjà utilisée pour un office passé")
        vider = {"nature": "numero", "numero": 1, "premiere": "", "derniere": ""}
        self.assertContains(self.envoyer("reference_modifier", reference.pk, **vider), "gardez-en")
        autre = Partition.objects.create(chant=self.ave, pages=1, fichier="x.pdf")
        self.lire("reference_supprimer", reference.pk)  # afficher la demande ne change rien
        ligne.refresh_from_db()
        self.assertEqual(ligne.partition, extrait)
        self.envoyer("reference_supprimer", reference.pk)
        ligne.refresh_from_db()
        self.assertEqual((ligne.partition, Reference.objects.count()), (autre, 0))
        self.assertContains(self.client.post(reverse("partition_supprimer", args=[autre.pk]), follow=True), "Déjà utilisée")
        Instance.objects.update(partitions_protegees=False)
        self.envoyer("partition_supprimer", autre.pk)
        self.assertFalse(Partition.objects.exists())

    def test_un_extrait_n_emporte_pas_les_pages_liees(self):
        ecrit, contenu = PdfWriter(), BytesIO()
        for n in range(6):
            page = ecrit.add_blank_page(300 + n, 842)
            page[NameObject("/Marque")] = TextStringObject(f"page{n}")
        for n in range(6):
            ecrit.add_annotation(n, Link(rect=(0, 0, 9, 9), target_page_index=(n + 1) % 6))
            ecrit.add_annotation(n, FreeText(text=f"note{n}", rect=(0, 0, 9, 9)))
        ecrit.write(contenu)
        self.recueil.fichier.save("x", contenu)
        self.ajouter("1", chant=self.ave.pk, premiere=2)
        extrait = b"".join(self.lire("partition", Partition.objects.get().pk).streaming_content)
        self.assertIn(b"note1", extrait)  # une annotation manuscrite reste
        self.assertIn(b"page1", extrait)
        self.assertNotIn(b"page2", extrait)


class LecteurTests(RepertoireBase):
    def test_par_morceaux(self):
        recueil = Recueil.objects.create(nom="Chants notés", sigle="CN", pages=3, fichier=pdf(pages=3))
        with recueil.fichier.open() as f:
            tout = f.read()
        adresse = reverse("recueil_fichier", args=[recueil.pk])
        entier = self.client.get(adresse)
        self.assertEqual((entier.status_code, entier["Accept-Ranges"], entier["Content-Length"]), (200, "bytes", str(len(tout))))
        fin = len(tout) - 1
        for demande, debut, dernier in (("0-9", 0, 9), ("5-", 5, fin), (f"{fin}-{fin + 500}", fin, fin)):
            with self.subTest(demande):
                r = self.client.get(adresse, headers={"range": f"bytes={demande}"})
                self.assertEqual((r.status_code, r["Content-Range"]), (206, f"bytes {debut}-{dernier}/{len(tout)}"))
                self.assertEqual(b"".join(r.streaming_content), tout[debut : dernier + 1])
                self.assertEqual(int(r["Content-Length"]), dernier + 1 - debut)
        self.assertEqual(self.client.get(adresse, headers={"range": f"bytes={len(tout)}-"}).status_code, 416)
        for demande in ("bytes=9-5", "bytes=-5", "bytes=0-1,4-5", "lignes=1-2"):
            self.assertIn(self.client.get(adresse, headers={"range": demande}).status_code, (200, 416))
        self.client.logout()
        self.assertEqual(self.client.get(adresse, headers={"range": "bytes=0-9"}).status_code, 302)

    def test_page_par_page(self):
        fichier = PdfWriter()
        for n in range(4):
            fichier.add_blank_page(300 + n, 842)
        contenu = BytesIO()
        fichier.write(contenu)
        recueil = Recueil.objects.create(nom="Chants notés", sigle="CN", pages=4, fichier=SimpleUploadedFile("r.pdf", contenu.getvalue()))
        extrait = Reference.objects.create(recueil=recueil, chant=Chant.objects.create(titre="Ave"), numero="1", premiere=2, derniere=3).partition
        for nom, pk, page, largeur in (("recueil_fichier", recueil.pk, 4, 303), ("partition", extrait.pk, 2, 302)):
            with self.subTest(nom):
                r = self.lire(nom, pk, page=page)
                lu = PdfReader(BytesIO(b"".join(r.streaming_content)))
                self.assertEqual([p.mediabox.width for p in lu.pages], [largeur])
                adresse = f"{reverse(nom, args=[pk])}?page={page}"
                self.assertEqual(self.client.get(adresse, headers={"if-none-match": r["ETag"]}).status_code, 304)
        for page in ("0", "3", "x", ""):  # hors de l'extrait, même si le recueil a cette page
            self.assertEqual(self.lire("partition", extrait.pk, page=page).status_code, 404)

    def test_present_pendant_la_saisie(self):
        recueil = Recueil.objects.create(nom="Chants notés", sigle="CN", pages=3, fichier=pdf(pages=3))
        self.assertContains(self.lire("recueil_sommaire", recueil.pk), 'data-remplir="id_premiere"')
        self.entrer(self.compte("v@exemple.org", "voir_partitions"))
        page = self.lire("recueil", recueil.pk)
        self.assertNotContains(page, "data-pdf")
        self.assertContains(page, 'data-lecteur="Chants notés"')


class DepotTests(RepertoireBase):
    def test_requetes_sans_rapport_avec_le_nombre_de_fichiers(self):
        def deposer(titre):
            Recueil.objects.create(nom=titre, sigle=titre).reference_set.create(chant=Chant.objects.create(titre=titre), numero="1")
            Depot.objects.create(auteur=self.maitre, titre=titre, fichier="x.pdf", pages=1)

        deposer("Ave Maria")
        n = self.requetes(reverse("depots"))
        for titre in ("Salve Regina", "Kyrie", "Gloria"):
            deposer(titre)
        self.assertEqual(self.requetes(reverse("depots")), n)
        lignes = self.lire("depots").context["lignes"]
        self.assertEqual([[c.titre for c in d.proches] for d in lignes], [["Ave Maria"], ["Salve Regina"], ["Kyrie"], ["Gloria"]])

    def test_lot(self):
        ave = Chant.objects.create(titre="Ave Maria")
        noms = ["012_Ave  Maria.pdf", "Salve.pdf", "Salve (orgue).pdf", "inutile.pdf"]
        faux = SimpleUploadedFile("faux.pdf", b"rien", "application/pdf")
        page = self.client.post(reverse("depots"), {"fichiers": [*(pdf(n) for n in noms), faux]}, follow=True)
        self.assertContains(page, "faux.pdf")
        a, s, o, i = lignes = page.context["lignes"]
        self.assertEqual([d.titre for d in lignes], ["Ave Maria", "Salve", "Salve (orgue)", "inutile"])
        self.assertEqual(a.proches, [ave])
        self.entrer(autre := self.compte("b@exemple.org", "gerer_repertoire", "voir_partitions"))
        self.assertEqual(self.lire("depots").context["lignes"], [])
        self.envoyer("depots_ranger", **{f"titre_{a.pk}": "Volé"})
        self.assertFalse(Partition.objects.exists())
        self.assertFalse(Depot.objects.filter(auteur=autre).exists())
        self.entrer(self.maitre)
        donnees = {f"titre_{d.pk}": d.titre for d in lignes}
        donnees |= {f"titre_{o.pk}": "salve", f"libelle_{o.pk}": "Orgue", f"chant_{a.pk}": ave.pk, f"chant_{i.pk}": "ignorer"}
        with self.captureOnCommitCallbacks(execute=True):
            self.envoyer("depots_ranger", **donnees)
        self.assertEqual({c.titre: c.partition_set.count() for c in Chant.objects.all()}, {"Ave Maria": 1, "Salve": 2})
        self.assertFalse(Depot.objects.exists())
        self.assertEqual(len(list(Path(settings.MEDIA_ROOT).rglob("*.pdf"))), 3)
        self.assertEqual(self.lire("partition", Partition.objects.get(libelle="Orgue").pk).status_code, 200)


    def test_homonymes_jamais_choisis_d_office(self):
        gloria = Chant.objects.create(titre="Gloria", messe="Messe A")
        self.client.post(reverse("depots"), {"fichiers": [pdf("Gloria.pdf")]})
        choisi = f'<option value="{gloria.pk}" selected>'
        self.assertContains(self.lire("depots"), choisi)
        Chant.objects.create(titre="Gloria", messe="Messe B")
        page = self.lire("depots")
        self.assertEqual(len(page.context["lignes"][0].proches), 2)
        self.assertIsNone(page.context["lignes"][0].choisi)
        self.assertNotContains(page, choisi)


class ProgrammeBase(RepertoireBase):
    def setUp(self):
        super().setUp()
        contenu_complet()
        self.messe = TypeOffice.objects.get(nom="Messe")
        # Ces offices suivent la date du jour : sans règle, leur programme type reste entier. Les règles : `ReglesTests`.
        LigneType.objects.update(jours="", sauf_avent=False, sauf_careme=False)
        self.chef, self.orgue = Fonction.objects.get(compose=True), Fonction.objects.get(nom="Organiste")
        self.office = self.creer_office(2)
        self.ana, self.bob = self.compte("ana@exemple.org"), self.compte("bob@exemple.org")  # sans aucun droit
        self.office.poste_set.create(fonction=self.chef, personne=self.ana)
        self.office.poste_set.create(fonction=self.orgue, personne=self.bob)
        self.entree, self.envoi = Moment.objects.get(nom="Entrée"), Moment.objects.get(nom="Envoi")
        self.ave, self.salve = (Chant.objects.create(titre=t) for t in ("Ave Maria", "Salve Regina"))

    def creer_office(self, jours, **champs):
        debut = now() + timedelta(days=jours)
        champs = {"type": self.messe, "publie": True} | champs
        return Office.objects.create(debut=debut, fin=debut + timedelta(hours=1), **champs)

    def composer(self, *lignes, version=0, office=None, jeton="", **plus):
        """Lignes (moment, chant, partition, texte)."""
        pk = lambda v: getattr(v, "pk", v) or ""  # noqa: E731
        colonnes = zip(*lignes) if lignes else [[]] * 4
        donnees = dict(zip(("moment", "song", "score", "text"), ([pk(v) for v in c] for c in colonnes)))
        donnees["custom"] = [""] * len(lignes)
        args = [jeton] * bool(jeton) + [(office or self.office).pk]
        self.reponse = self.envoyer("programme_composer" + "_lien" * bool(jeton), *args, version=version, **donnees | plus)
        return Programme.objects.filter(office=office or self.office).first()


class ReglesTests(ProgrammeBase):
    """Moments prévus selon le jour. 6 juin 2100 : un dimanche ; le 7 : un lundi ordinaire."""

    def setUp(self):
        super().setUp()
        self.gloria, self.pu = (Moment.objects.get(nom=n) for n in ("Gloria", "Prière universelle"))
        self.dimanche, self.lundi = self.le(6), self.le(7)

    def le(self, jour, **champs):
        debut = make_aware(datetime(2100, 6, jour, 10))
        return Office.objects.create(type=self.messe, debut=debut, fin=debut + timedelta(hours=1), publie=True, **champs)

    def ouvrir(self, office, *moments):
        programme = Programme.objects.create(office=office)
        for n, m in enumerate(moments):
            programme.ligne_set.create(ordre=n, moment=m)
        return programme

    def prevus(self, office):
        return [x.moment for x in depart(Acces(office, self.maitre))]

    def test_bouton_des_regles_habituelles(self):
        self.assertIn(self.gloria, self.prevus(self.lundi))  # sans règle, rien ne change
        self.assertContains(self.lire("type_programme", self.messe.pk), "Appliquer les règles habituelles")
        LigneType.objects.filter(programme__type=self.messe, moment=self.pu).update(jours="dimanches")
        self.envoyer("type_programme", self.messe.pk, action="habituelles")
        regles = {x.moment: (x.jours, x.sauf_avent, x.sauf_careme) for x in self.messe.programmetype.lignetype_set.exclude(jours="")}
        self.assertEqual(regles, {self.gloria: ("fetes", True, True), self.pu: ("dimanches", False, False)})  # une règle déjà posée reste
        self.assertNotContains(self.lire("type_programme", self.messe.pk), "Appliquer les règles habituelles")
        self.assertIn(self.gloria, self.prevus(self.dimanche))
        self.assertNotIn(self.gloria, self.prevus(self.lundi))
        vepres = TypeOffice.objects.get(nom="Vêpres")  # une prière universelle, mais pas une messe
        ProgrammeType.objects.get_or_create(type=vepres)[0].remplacer([self.pu])
        self.assertNotContains(self.lire("type_programme", vepres.pk), "Appliquer les règles habituelles")

    def test_nouvelle_instance(self):
        ProgrammeType.objects.all().delete()
        installer("default", [])
        self.assertFalse(ProgrammeType.objects.exists())  # une mise à jour ne pose rien
        migration = mock.Mock(app_label="repertoire")
        migration.name = "0004_programmes"
        installer("default", [(migration, False)])
        lignes = LigneType.objects.exclude(jours="").values_list("programme__type__nom", "moment__nom", "jours", "sauf_avent")
        attendues = {(t, m, j, a) for t in ("Messe", "Messe internationale") for m, j, a in (("Gloria", "fetes", True), ("Prière universelle", "solennites", False))}
        self.assertEqual(set(lignes), attendues)

    def test_regler_un_moment_et_copier(self):
        ligne = self.messe.programmetype.lignetype_set.get(moment=self.gloria)
        self.envoyer("type_programme", self.messe.pk, action="regle", ligne=ligne.pk, **{f"m{ligne.pk}-jours": "semaine", f"m{ligne.pk}-sauf_avent": "on"})
        ligne.refresh_from_db()
        self.assertEqual((ligne.jours, ligne.sauf_avent, ligne.sauf_careme), ("semaine", True, False))
        self.assertContains(self.lire("type_programme", self.messe.pk), "En semaine (hors solennités et fêtes), sauf Avent")
        self.envoyer("type_programme", self.messe.pk, action="regle", ligne=ligne.pk, **{f"m{ligne.pk}-jours": "inconnu"})
        ligne.refresh_from_db()
        self.assertEqual(ligne.jours, "semaine")
        vepres = TypeOffice.objects.get(nom="Vêpres")
        self.envoyer("type_programme", vepres.pk, action="copier", source=self.messe.programmetype.pk)
        self.assertEqual(vepres.programmetype.lignetype_set.get(moment=self.gloria).jours, "semaine")

    def test_priere_universelle_dans_l_octave_de_paques(self):
        debut = make_aware(datetime(2027, 3, 31, 10))  # mercredi de Pâques
        mercredi = Office.objects.create(type=self.messe, debut=debut, fin=debut + timedelta(hours=1), publie=True)
        ligne = self.messe.programmetype.lignetype_set.get(moment=self.pu)
        LigneType.objects.filter(pk=ligne.pk).update(jours="solennites")
        self.assertIn(self.pu, self.prevus(mercredi))  # gardée par défaut
        self.envoyer("type_programme", self.messe.pk, action="regle", ligne=ligne.pk, **{f"m{ligne.pk}-jours": "solennites", f"m{ligne.pk}-sauf_octave": "on"})
        self.assertNotIn(self.pu, self.prevus(mercredi))
        self.assertIn(self.pu, self.prevus(self.dimanche))

    def test_adapter_les_programmes_encore_vides(self):
        LigneType.objects.filter(programme__type=self.messe, moment__in=[self.gloria, self.pu]).update(jours="dimanches")
        vide = self.ouvrir(self.lundi, self.entree, self.gloria, self.envoi)
        incomplet = self.ouvrir(self.dimanche, self.entree, self.gloria, self.envoi)
        laisse = self.ouvrir(self.le(8), self.entree, self.gloria)
        intouchables = [self.ouvrir(self.le(j), self.entree, self.gloria) for j in (9, 10, 11, 14, 15)]
        avec_chant, avec_texte, avec_libre, publie, annule = intouchables
        avec_chant.ligne_set.filter(moment=self.entree).update(chant=self.ave)
        avec_texte.ligne_set.filter(moment=self.gloria).update(texte="récité")
        avec_libre.ligne_set.create(ordre=9, libre="Bénédiction")
        Programme.objects.filter(pk=publie.pk).update(publie=True)
        Office.objects.filter(pk=annule.office_id).update(annule=True)
        page = self.lire("type_programme", self.messe.pk)
        self.assertEqual([(p, r, a) for p, _l, r, a in page.context["adaptables"]], [(incomplet, [], [self.pu]), (vide, [self.gloria], []), (laisse, [self.gloria], [])])
        self.assertContains(page, "Adapter ces programmes")
        choisis = [vide.office_id, incomplet.office_id, *(p.office_id for p in intouchables)]
        self.envoyer("type_programme", self.messe.pk, action="adapter", office=choisis)
        moments = lambda p: [x.moment for x in p.ligne_set.all()]  # noqa: E731
        self.assertEqual(moments(vide), [self.entree, self.envoi])
        self.assertEqual(moments(incomplet), [self.entree, self.gloria, self.pu, self.envoi])
        for p in (laisse, *intouchables):
            self.assertIn(self.gloria, moments(p))
        # Régler le répertoire ne suffit pas : il faut aussi pouvoir composer.
        self.entrer(self.compte("regle@exemple.org", "gerer_repertoire", "voir_planning"))
        self.envoyer("type_programme", self.messe.pk, action="adapter", office=[laisse.office_id])
        self.assertIn(self.gloria, moments(laisse))


class ProgrammeTests(ProgrammeBase):
    def test_references_des_chants_lues_ensemble(self):
        recueil = Recueil.objects.create(nom="Recueil", sigle="RR")
        for chant in (self.ave, self.salve):
            recueil.reference_set.create(chant=chant, numero=chant.titre)
        self.composer((self.entree, self.ave, "", ""), (self.envoi, self.salve, "", ""))
        acces = Acces(self.office, self.maitre)
        self.assertTrue(acces.programme)
        with self.assertNumQueries(3):
            self.assertEqual([str(x.chant.premiere_reference) for x in depart(acces)], ["RR Ave Maria", "RR Salve Regina"])

    def test_programme_type_puis_composition(self):
        page = self.lire("programme_composer", self.office.pk)
        self.assertEqual(page.context["lignes"][0].moment, self.entree)
        self.assertEqual(len(page.context["lignes"]), 13)
        p = self.composer((self.envoi, self.salve, "", "couplet 1"), ("", "", "", " Silence "), ("", "", "", ""), (self.entree, self.ave, "", ""))
        self.assertEqual([(x.chant, x.texte) for x in p.ligne_set.all()], [(self.salve, "couplet 1"), (None, "Silence"), (self.ave, "")])
        self.assertFalse(p.publie)
        self.assertContains(self.lire("office", self.office.pk), "Salve Regina")
        self.assertEqual(self.composer(version=1).ligne_set.count(), 0)

    def test_deux_personnes_en_meme_temps(self):
        self.composer((self.entree, self.ave, "", ""))
        self.composer((self.entree, self.salve, "", ""))
        self.assertContains(self.reponse, "entre-temps")
        self.assertContains(self.reponse, "Salve Regina")  # la saisie n'est pas perdue
        self.assertEqual(Ligne.objects.get().chant, self.ave)

    def test_donnees_fausses(self):
        autre = Partition.objects.create(chant=self.salve, pages=1, fichier="x.pdf")
        personnelle = Partition.objects.create(chant=self.ave, pages=1, fichier="x.pdf", proprietaire=self.ana, etat="personnelle")
        self.composer((self.entree, self.ave, autre, ""), ("99999999999999", "x", "-1", "texte"), (self.entree, self.ave, personnelle, ""))
        self.assertEqual([x.partition for x in Ligne.objects.all()], [None, None, None])
        self.envoyer("programme_composer", self.office.pk, version=1, moment=["1", "2"], song=["1"])
        self.assertEqual(Ligne.objects.count(), 3)

    def test_qui_compose(self):
        """Le chef affecté, sans aucun droit ; jamais l'organiste, ni le chef d'un autre office."""
        self.entrer(self.ana)
        self.assertContains(self.lire("office", self.office.pk), "Composer")
        self.assertIsNotNone(self.composer((self.entree, self.ave, "", "")))
        autre = self.creer_office(3)
        autre.poste_set.create(fonction=self.orgue, personne=self.ana)
        self.composer((self.entree, self.ave, "", ""), office=autre)
        self.assertEqual(self.reponse.status_code, 403)
        self.assertEqual(self.lire("programme_chercher", autre.pk).status_code, 403)
        self.entrer(self.bob)
        self.assertNotContains(self.lire("office", self.office.pk), "Programme des chants")  # encore un brouillon
        self.composer((self.entree, self.salve, "", ""), version=1)
        self.assertEqual(self.reponse.status_code, 403)
        self.entrer(self.compte("x@exemple.org"))
        self.assertEqual(self.lire("programme_composer", self.office.pk).status_code, 404)
        self.client.logout()
        self.assertEqual(self.lire("programme_composer", self.office.pk).status_code, 302)

    def test_notifications(self):
        def recues(compte):
            return [n.texte.split(" : ")[0] for n in Notification.objects.filter(destinataire=compte, texte__startswith="Programme").order_by("pk")]

        self.entrer(self.ana)
        self.composer((self.entree, self.ave, "", ""))
        self.assertEqual(recues(self.bob), [])
        self.envoyer("programme_publier", self.office.pk)
        self.envoyer("programme_publier", self.office.pk)
        self.composer((self.entree, self.ave, "", ""), version=1)  # rien de changé
        self.composer((self.entree, self.salve, "", ""), (self.envoi, self.ave, "", ""), version=2)
        self.assertEqual(recues(self.bob), ["Programme des chants publié", "Programme des chants modifié"])
        self.assertEqual(recues(self.ana), [])

    def test_repasser_en_brouillon(self):
        def recues():
            return Notification.objects.filter(destinataire=self.bob, texte__startswith="Programme des chants retiré").count()

        self.composer((self.entree, self.ave, "", ""), publier="1")
        self.entrer(self.bob)
        self.assertNotContains(self.lire("office", self.office.pk), "Repasser en brouillon")
        self.assertEqual(self.envoyer("programme_depublier", self.office.pk).status_code, 403)
        self.entrer(self.ana)
        self.assertContains(self.lire("office", self.office.pk), "Repasser en brouillon")
        self.envoyer("programme_depublier", self.office.pk)
        self.envoyer("programme_depublier", self.office.pk)  # double clic : une seule notification
        self.assertEqual(recues(), 1)
        p = self.composer((self.entree, self.salve, "", ""), version=1)  # saisie ouverte avant
        self.assertContains(self.reponse, "entre-temps")
        self.assertEqual((p.publie, p.ligne_set.get().chant), (False, self.ave))
        self.entrer(self.bob)
        self.assertNotContains(self.lire("office", self.office.pk), "Ave Maria")
        Instance.objects.update(prevenir_brouillon=False)
        self.entrer(self.ana)
        self.envoyer("programme_publier", self.office.pk)
        self.envoyer("programme_depublier", self.office.pk)
        self.assertEqual(recues(), 1)

    def test_acces_aux_partitions_du_programme(self):
        """Sans droit sur le répertoire : ce qui sert à ses offices publiés, rien d'autre."""
        commune, autre = (Partition.objects.create(chant=self.ave, pages=1, fichier=f"{n}.pdf") for n in "ab")
        pour_orgue = Partition.objects.create(chant=self.ave, pages=1, fichier="o.pdf")
        pour_orgue.fonctions.add(self.orgue)
        self.composer((self.entree, self.ave, commune, ""))
        visibles = lambda qui: set(Partition.objects.visibles(qui))  # noqa: E731
        self.assertEqual(visibles(self.bob), set())
        self.envoyer("programme_publier", self.office.pk)
        self.assertEqual(visibles(self.bob), {commune, pour_orgue})
        self.assertEqual(visibles(self.ana), {commune})
        self.entrer(self.bob)
        self.assertEqual(self.lire("chant", self.ave.pk).status_code, 200)
        self.assertEqual(self.lire("chant", self.salve.pk).status_code, 404)
        Office.objects.update(publie=False)
        self.assertEqual(visibles(self.bob), set())

    def test_exterieur(self):
        passage = Exterieur.objects.create(nom="De passage")
        jeton = creer(Lien.Nature.EXTERIEUR, exterieur=passage)
        self.client.logout()
        self.composer((self.entree, self.ave, "", ""), jeton=jeton)
        self.assertEqual(self.reponse.status_code, 404)  # pas affecté
        poste = self.office.poste_set.create(fonction=self.orgue, exterieur=passage, confirme=True)
        self.composer((self.entree, self.ave, "", ""), jeton=jeton)
        self.assertEqual(self.reponse.status_code, 403)  # affecté, mais pas chef
        poste.fonction = self.chef
        poste.save()
        self.assertContains(self.lire("acces", jeton), "Composer")
        self.assertIsNotNone(self.composer((self.entree, self.ave, "", ""), jeton=jeton, publier="1"))
        self.assertNotContains(self.lire("programme_chercher_lien", jeton, self.office.pk, q="ave"), reverse("chant_creer"))
        Chant.objects.filter(pk=self.ave.pk).update(paroles="Parolesecrete")
        par_lien = self.lire("programme_chercher_lien", jeton, self.office.pk, q="parolesecrete", all=1)
        self.assertNotContains(par_lien, str(self.ave))  # les paroles ne sont pas fouillées par un lien
        self.assertNotContains(par_lien, "Parolesecrete")
        self.assertContains(self.lire("acces", jeton), "Ave Maria")
        self.assertEqual(self.lire("programme_chercher_lien", "faux", self.office.pk).status_code, 404)
        self.assertEqual(self.lire("chants").status_code, 302)
        Office.objects.update(debut=now() - timedelta(days=2), fin=now() - timedelta(days=1))
        self.composer((self.entree, self.salve, "", ""), version=1, jeton=jeton)
        self.assertEqual(self.reponse.status_code, 404)  # office passé

    def test_propositions_et_usage(self):
        avent = Temps.objects.get(saison="avent")
        Temps.objects.update(saison="")
        Temps.objects.filter(pk=avent.pk).update(saison=saison(localdate(self.office.debut)))
        du_temps = Chant.objects.create(titre="Viens")
        du_temps.moments.add(self.entree)
        du_temps.temps.add(avent)
        self.ave.moments.add(self.entree)
        passe = self.creer_office(-3)
        self.composer((self.entree, self.ave, "", ""), (self.envoi, self.ave, "", ""), office=passe, publier="1")
        self.composer((self.entree, self.ave, "", ""), office=self.creer_office(-9, annule=True), publier="1")
        self.composer((self.entree, self.ave, "", ""), office=self.creer_office(-9))  # brouillon
        lien = reverse("chant_creer") + "?title=xyz"
        self.assertContains(self.lire("programme_chercher", self.office.pk, q="xyz"), lien)
        page = self.lire("programme_chercher", self.office.pk, moment=self.entree.pk)
        self.assertEqual([c.titre for c in page.context["chants"]], ["Viens", "Ave Maria"])
        self.assertContains(page, "Chanté 1 fois, le")
        self.assertEqual([c.titre for c in self.lire("chants", sort="usage").context["page"]][-1], "Ave Maria")

    def test_tris_reference_et_cote(self):
        recueil = Recueil.objects.create(nom="Ordre", sigle="AAA")
        b, a, sans = (Chant.objects.create(titre=t, cote=c) for t, c in (("Bb", "Z1"), ("Aa", "B2"), ("Cc", "")))
        Reference.objects.create(recueil=recueil, chant=b, numero="10")
        Reference.objects.create(recueil=recueil, chant=a, numero="9")
        multi = Chant.objects.create(titre="Dd")
        Reference.objects.create(recueil=recueil, chant=multi, numero="20")
        Reference.objects.create(recueil=recueil, chant=multi, numero="2")  # la plus petite, saisie en second
        titres = lambda tri: [c.titre for c in self.lire("chants", sort=tri).context["page"]]
        self.assertEqual(titres("reference")[:3], ["Dd", "Aa", "Bb"])  # 2, 9, 10
        self.assertContains(self.lire("chants", sort="reference"), "AAA 20")
        self.assertNotIn(titres("reference").index("Cc"), (0, 1))
        self.assertEqual(titres("shelfmark")[:2], ["Aa", "Bb"])
        self.assertNotIn(titres("shelfmark").index("Cc"), (0, 1))

    def test_propositions_limitees_au_moment(self):
        self.ave.moments.add(self.entree)
        proposes = lambda **p: {c.titre for c in self.lire("programme_chercher", self.office.pk, **p).context["chants"]}  # noqa: E731
        self.assertEqual(proposes(moment=self.entree.pk), {"Ave Maria"})
        self.assertEqual(proposes(moment=self.envoi.pk), set())  # même un chant sans aucun moment
        self.assertEqual(proposes(moment=self.envoi.pk, all="1"), {"Ave Maria", "Salve Regina"})
        self.assertEqual(proposes(moment=self.envoi.pk, q="ave"), set())
        for tout in ("custom", ""):
            self.assertEqual(proposes(moment=tout), {"Ave Maria", "Salve Regina"})

    def test_prevu_pour_ce_jour(self):
        psautier = Recueil.objects.create(nom="Psautier", sigle="PS")
        jour = jour_liturgique(self.office)
        Reference.objects.create(recueil=psautier, chant=self.salve, nature="celebration", numero=f"{jour.nom}, {jour.annee}")
        Reference.objects.create(recueil=psautier, chant=self.ave, nature="celebration", numero=f"{jour.nom}, année Z")
        page = self.lire("programme_chercher", self.office.pk)
        self.assertEqual([c.titre for c in page.context["chants"]], ["Salve Regina", "Ave Maria"])
        self.assertContains(page, "Prévu pour ce jour", 1)

    def test_moment_personnalise(self):
        p = self.composer(
            ("custom", self.ave, "", ""), (self.envoi, self.salve, "", ""), ("custom", "", "", ""), custom=[" Bénédiction ", "ignoré", ""]
        )
        self.assertEqual([(x.moment, x.libre) for x in p.ligne_set.all()], [(None, "Bénédiction"), (self.envoi, "")])
        self.assertContains(self.lire("office", self.office.pk), "Bénédiction")
        self.assertContains(self.lire("programme_composer", self.office.pk), 'value="custom" selected', 1)
        page = self.lire("programme_ligne", self.office.pk, moment="custom", custom="Bénédiction", select=self.ave.pk)
        self.assertContains(page, 'value="Bénédiction"')
        self.assertContains(self.lire("programme_ligne", self.office.pk, moment="custom", clear=""), 'value="custom" selected')
        p = self.composer(("custom", self.ave, "", ""), version=1, custom=["Dédicace"], publier="1")
        self.assertEqual(p.ligne_set.get().libre, "Dédicace")  # le nom seul a changé
        garde = PdfReader(BytesIO(b"".join(self.lire("programme_pdf", self.office.pk).streaming_content))).pages[0]
        self.assertIn("Dédicace", garde.extract_text())

    def test_choisir_et_copier(self):
        reservee = Partition.objects.create(chant=self.ave, pages=1, fichier="o.pdf", libelle="A")
        reservee.fonctions.add(self.orgue)
        commune = Partition.objects.create(chant=self.ave, pages=1, fichier="x.pdf", libelle="B")
        page = self.lire("programme_ligne", self.office.pk, moment=self.entree.pk, select=self.ave.pk, text="c. 1")
        ligne = page.context["ligne"]
        self.assertEqual((ligne.moment, ligne.chant, ligne.partition, ligne.texte), (self.entree, self.ave, commune, "c. 1"))
        autre = self.creer_office(5)
        source = self.composer((self.envoi, self.ave, commune, "fin"), office=autre)
        page = self.lire("programme_composer", self.office.pk, copy=source.pk)
        self.assertEqual([(x.moment, x.chant, x.texte) for x in page.context["lignes"]], [(self.envoi, self.ave, "fin")])
        self.assertFalse(Programme.objects.filter(office=self.office).exists())

    def test_chant_utilise(self):
        self.composer((self.entree, self.ave, "", ""))
        self.envoyer("chant_supprimer", self.ave.pk)
        self.envoyer("chant_fusionner", self.ave.pk, vers=self.salve.pk, confirmer="on")
        self.assertEqual(Ligne.objects.get().chant, self.salve)
        self.assertFalse(Chant.objects.filter(pk=self.ave.pk).exists())

    def test_publier_perime_les_saisies_ouvertes(self):
        self.entrer(self.ana)
        self.composer((self.entree, self.ave, "", ""))
        self.envoyer("programme_publier", self.office.pk)
        p = self.composer((self.entree, self.salve, "", ""), version=1)
        self.assertContains(self.reponse, "entre-temps")
        self.assertEqual((p.publie, p.ligne_set.get().chant), (True, self.ave))

    def test_pas_de_lien_vers_une_fiche_fermee(self):
        self.composer((self.entree, self.ave, "", ""), publier="1")
        adresse = reverse("chant", args=[self.ave.pk])
        self.assertContains(self.lire("office", self.office.pk), adresse)
        self.entrer(self.compte("c@exemple.org", "voir_planning"))
        page = self.lire("office", self.office.pk)
        self.assertContains(page, "Ave Maria")
        self.assertNotContains(page, adresse)


class ValeursLimitesTests(ProgrammeBase):
    def test_programme_le_plus_long_accepte(self):
        """Une ligne vide envoie aussi son champ de recherche : la limite de Django ne doit pas couper avant la nôtre."""
        self.entrer(self.ana)
        self.composer(*[(self.entree, "", "", f"Texte {n}") for n in range(LIGNES_MAX)], q=[""] * LIGNES_MAX)
        self.assertEqual(self.reponse.status_code, 302)
        self.assertEqual(Ligne.objects.count(), LIGNES_MAX)

    def test_filtre_sans_etiquette_mis_en_evidence(self):
        Etiquette.objects.get_or_create(nom="Procession")
        page = self.lire("type_programme", self.messe.pk, label="none")
        self.assertContains(page, '<a class="b plein" href="?label=none">')
        self.assertNotContains(self.lire("type_programme", self.messe.pk), '<a class="b plein" href="?label=none">')

    def test_nombre_forge(self):
        """« ² » passe `isdigit` mais pas `int`."""
        for valeur in ("²", "9" * 5000, "x", ""):
            for action, champ in (("ajouter", "moment"), ("retirer", "ligne"), ("copier", "source")):
                self.assertEqual(self.envoyer("type_programme", self.messe.pk, action=action, **{champ: valeur}).status_code, 302)

    def test_caractere_nul_dans_une_recherche(self):
        for nom, args in (("programme_chercher", [self.office.pk]), ("chants_chercher", []), ("recueil_perso_chercher", [])):
            self.assertEqual(list(self.lire(nom, *args, q="Av\0e").context["chants"]), [self.ave])

    def test_caractere_nul_retire(self):
        self.entrer(self.ana)
        adresse = reverse("maker_office", args=[self.office.pk])
        self.assertContains(self.client.post(adresse, {"meeting": "Orgue\0 en panne"}), "Enregistré.")
        self.office.refresh_from_db()
        self.assertEqual(self.office.note_reunion, "Orgue en panne")
        donnees = {"version": 0, "moment": ["custom"], "song": [""], "score": [""], "text": ["Si\0lence"], "custom": ["Avant\0 tout"]}
        self.assertContains(self.client.post(adresse, donnees, headers={"HX-Request": "true"}), "Enregistré.")
        x = Ligne.objects.get()
        self.assertEqual((x.libre, x.texte), ("Avant tout", "Silence"))
        self.assertContains(self.client.post(adresse, donnees | {"mass": "a\0"}, headers={"HX-Request": "true"}), "Choisissez un ordinaire de messe.", status_code=200)


class ProgrammePdfTests(ProgrammeBase):
    def deposer(self, jeton="", **fichier):
        args = [jeton] * bool(jeton) + [self.office.pk]
        return self.envoyer("programme_fichier" + "_lien" * bool(jeton), *args, **fichier or {"fichier": pdf(pages=2)})

    def fichiers(self):
        return [p.relative_to(settings.MEDIA_ROOT).as_posix() for p in Path(settings.MEDIA_ROOT).rglob("*.pdf")]

    def pages(self, *args, nom="programme_pdf", **parametres):
        reponse = self.lire(nom, *args or [self.office.pk], **parametres)
        return len(PdfReader(BytesIO(b"".join(reponse.streaming_content))).pages)

    def test_masque_puis_rend_le_programme(self):
        commune = Partition.objects.create(chant=self.ave, pages=1, fichier="a.pdf")
        self.composer((self.entree, self.ave, commune, ""), publier="1")
        self.assertRedirects(self.deposer(), reverse("office", args=[self.office.pk]))
        page = self.lire("office", self.office.pk)
        self.assertContains(page, "Ce PDF masque le programme saisi")
        self.assertNotContains(page, "Ave Maria")
        for mode in ("", "booklet", "cover", "sheet"):
            self.assertEqual(self.pages(mode=mode), 2)
        self.assertEqual(self.pages(page=2), 1)
        self.assertEqual(self.lire("programme_pdf", self.office.pk, page=3).status_code, 404)
        self.assertFalse(Partition.objects.visibles(self.bob).exists())
        self.entrer(self.bob)
        self.assertEqual(self.lire("chant", self.ave.pk).status_code, 404)
        self.entrer(self.maitre)
        self.assertContains(self.lire("programme_retirer", self.office.pk), "redeviendra visible")
        self.assertEqual(len(self.fichiers()), 1)
        with self.captureOnCommitCallbacks(execute=True):
            self.envoyer("programme_retirer", self.office.pk)
        self.assertEqual(self.fichiers(), [])
        self.assertContains(self.lire("office", self.office.pk), "Ave Maria")
        self.assertEqual(set(Partition.objects.visibles(self.bob)), {commune})

    def test_retrait_pendant_un_remplacement(self):
        """Le PDF remplacé pendant l'attente du verrou : c'est le nouveau fichier qui part."""
        self.entrer(self.maitre)
        with self.captureOnCommitCallbacks(execute=True):
            self.deposer()

        def attendre(source, **filtre):
            if getattr(getattr(source, "query", None), "select_for_update", False):
                objet = ProgrammePdf.objects.get()
                objet.fichier.storage.delete(objet.fichier.name)
                objet.fichier = pdf(pages=3)
                objet.save()
            return get_object_or_404(source, **filtre)

        with mock.patch("repertoire.views.get_object_or_404", side_effect=attendre), self.captureOnCommitCallbacks(execute=True):
            self.envoyer("programme_retirer", self.office.pk)
        self.assertFalse(ProgrammePdf.objects.exists())
        self.assertEqual(self.fichiers(), [])

    def test_masque_l_usage_et_la_copie(self):
        passe = self.creer_office(-3)
        self.composer((self.entree, self.ave, "", ""), office=passe, publier="1")
        usage = lambda: Chant.objects.avec_usage().get(pk=self.ave.pk).fois  # noqa: E731
        self.assertEqual(usage(), 1)
        ProgrammePdf.objects.create(office=passe, fichier="p.pdf", pages=1)
        self.assertIsNone(usage())
        self.assertEqual(len(self.lire("programme_composer", self.office.pk).context["sources"]), 1)
        self.entrer(self.ana)  # chef de cet office seulement
        self.assertEqual(self.lire("programme_composer", self.office.pk).context["sources"], [])

    def test_remplacer_et_effacer_avec_l_office(self):
        self.deposer()
        [ancien] = self.fichiers()
        self.assertRegex(ancien, r"^programmepdfs/\w{24}\.pdf$")
        with self.captureOnCommitCallbacks(execute=True):
            self.deposer(fichier=pdf(pages=3))
        [nouveau] = self.fichiers()
        self.assertNotEqual(ancien, nouveau)
        self.assertEqual(ProgrammePdf.objects.get().pages, 3)
        with self.captureOnCommitCallbacks(execute=True):
            self.office.delete()
        self.assertEqual(self.fichiers(), [])

    def test_fichiers_refuses(self):
        faux = SimpleUploadedFile("faux.pdf", b"<html>", "application/pdf")
        for fichier in (faux, pdf(mdp="secret")):
            self.assertEqual(self.deposer(fichier=fichier).status_code, 200)
        Instance.objects.update(taille_pdf=0)
        self.assertContains(self.deposer(), "dépasse")
        self.assertFalse(ProgrammePdf.objects.exists())
        self.assertEqual(self.fichiers(), [])

    def test_droits_des_comptes(self):
        self.entrer(self.bob)  # affecté, mais pas chef
        self.assertEqual(self.deposer().status_code, 403)
        self.entrer(self.ana)
        self.deposer()
        self.entrer(self.bob)
        page = self.lire("office", self.office.pk)
        self.assertContains(page, "Voir le programme (PDF)")
        self.assertNotContains(page, "Remplacer le PDF")
        self.assertEqual(self.pages(), 2)
        self.assertEqual(self.envoyer("programme_retirer", self.office.pk).status_code, 403)
        self.entrer(self.compte("cleo@exemple.org"))  # ni affectée, ni droit de voir le planning
        self.assertEqual(self.lire("programme_pdf", self.office.pk).status_code, 404)
        self.entrer(self.compte("dan@exemple.org", modele="Organiste"))  # voit le planning, pas affecté
        self.assertEqual(self.pages(), 2)
        Office.objects.update(publie=False)
        self.assertEqual(self.lire("programme_pdf", self.office.pk).status_code, 404)
        self.client.logout()
        for nom in ("programme_pdf", "programme_fichier", "programme_retirer"):
            self.assertIn(reverse("connexion"), self.lire(nom, self.office.pk).url)
        self.assertTrue(ProgrammePdf.objects.exists())

    def test_exterieur(self):
        passage = Exterieur.objects.create(nom="De passage")
        jeton = creer(Lien.Nature.EXTERIEUR, exterieur=passage)
        self.deposer()
        self.client.logout()
        lire = lambda nom: self.lire(f"{nom}_lien", jeton, self.office.pk).status_code  # noqa: E731
        self.assertEqual(lire("programme_pdf"), 404)  # pas affecté
        poste = self.office.poste_set.create(fonction=self.orgue, exterieur=passage, confirme=True)
        self.assertContains(self.lire("acces", jeton), "Voir le programme (PDF)")
        self.assertEqual(self.pages(jeton, self.office.pk, nom="programme_pdf_lien"), 2)
        self.assertEqual(self.lire("programme_pdf_lien", "faux", self.office.pk).status_code, 404)
        self.assertEqual(self.deposer(jeton).status_code, 403)
        poste.fonction = self.chef
        poste.save()
        self.assertEqual(lire("programme_fichier"), 200)
        self.deposer(jeton, fichier=pdf(pages=3))
        self.assertEqual(ProgrammePdf.objects.get().pages, 3)
        self.envoyer("programme_retirer_lien", jeton, self.office.pk)
        self.assertFalse(ProgrammePdf.objects.exists())
        self.deposer(jeton)
        Office.objects.update(debut=now() - timedelta(days=2), fin=now() - timedelta(days=1))
        self.assertEqual(lire("programme_pdf"), 404)  # office passé

    def test_avis_et_saisie_en_cours(self):
        recues = lambda: list(Notification.objects.filter(destinataire=self.bob).order_by("pk").values_list("texte", flat=True))  # noqa: E731
        self.deposer()
        self.assertIn("publié", recues()[-1])
        self.deposer()
        self.assertIn("modifié", recues()[-1])
        n = len(recues())
        self.composer((self.entree, self.ave, "", ""), publier="1")  # saisie ouverte avant l'envoi : gardée, sans avis
        self.assertContains(self.lire("office", self.office.pk), "masqué par le PDF")
        self.envoyer("programme_depublier", self.office.pk)
        self.assertTrue(Programme.objects.get().publie)
        self.assertEqual(len(recues()), n)

    @override_settings(DEMO=True)
    def test_rien_en_demonstration(self):
        self.assertEqual(self.deposer().status_code, 403)
        self.assertFalse(ProgrammePdf.objects.exists())


class LivretBase(ProgrammeBase):
    """Chaque partition a sa largeur de page, qui la trahit dans le PDF assemblé."""

    def partition(self, chant, largeur, pages=1, **champs):
        fonctions = champs.pop("fonctions", [])
        p = Partition.objects.create(chant=chant, pages=pages, fichier=pdf(pages=pages, largeur=largeur), **champs)
        p.fonctions.set(fonctions)
        return p

    def recu(self, qui, office=None, **GET):
        self.entrer(qui)
        reponse = self.lire("programme_pdf", (office or self.office).pk, **GET) if GET else self.lire("programme_pdf", (office or self.office).pk)
        self.assertEqual(reponse.status_code, 200)
        return PdfReader(BytesIO(b"".join(reponse.streaming_content)))

    def largeurs(self, lu):
        return [round(p.mediabox.width) for p in lu.pages]


class LivretTests(LivretBase):
    def test_priorites(self):
        commune = self.partition(self.ave, 301, pages=2)
        self.partition(self.ave, 302, fonctions=[self.orgue])
        autre = self.partition(self.salve, 303)
        self.partition(self.salve, 304, proprietaire=self.ana, etat="personnelle")
        self.composer((self.entree, self.ave, commune, "cœur – c. 1"), (self.envoi, self.salve, autre, ""), publier="1")
        self.assertEqual(self.largeurs(self.recu(self.maitre)), [595, 301, 301, 303])
        self.assertEqual(self.largeurs(self.recu(self.ana)), [595, 301, 301, 304])  # chef : la sienne
        bob = self.recu(self.bob)
        self.assertEqual(self.largeurs(bob), [595, 302, 303])  # organiste : celle de sa fonction
        garde = bob.pages[0].extract_text()
        for texte in ("Ave Maria", "cœur – c. 1", "Messe", "Entrée"):
            self.assertIn(texte, garde)
        self.assertNotIn("bob Test", garde)
        self.assertEqual([o.title for o in bob.outline], ["Entrée – Ave Maria", "Envoi – Salve Regina"])

    def test_modes_du_pdf(self):
        seule, double = self.partition(self.ave, 301), self.partition(self.salve, 303, pages=2)
        recueil = Recueil.objects.create(nom="Chants notés", sigle="CN", pages=5, fichier=pdf(pages=5, largeur=305))
        Reference.objects.create(recueil=recueil, chant=self.ave, numero="12", premiere=2, derniere=2)
        self.composer((self.entree, self.ave, seule, ""), (self.envoi, self.salve, double, ""), publier="1")
        self.assertEqual(self.largeurs(self.recu(self.maitre)), [595, 301, 303, 303])  # simple : aucune page blanche
        livret = self.recu(self.maitre, mode="booklet")
        self.assertEqual(self.largeurs(livret), [595, 301, 303, 303, 303])  # une blanche : la double commence à gauche
        self.assertIn("CN 12", livret.pages[0].extract_text())
        self.assertEqual(len(self.recu(self.maitre, mode="cover").pages), 1)

    def test_numeros_de_page(self):
        """Toujours en haut à droite de ce qu'on voit, même sur une page tournée ou recadrée."""
        ecrit, contenu = PdfWriter(), BytesIO()
        for tour in (0, 90, 180, 270):
            page = ecrit.add_blank_page(500, 800)
            page.cropbox = RectangleObject((50, 100, 450, 700))
            page.rotate(tour)
        ecrit.write(contenu)
        fichier = SimpleUploadedFile("t.pdf", contenu.getvalue())
        p = Partition.objects.create(chant=self.ave, pages=4, fichier=fichier)
        self.composer((self.entree, self.ave, p, ""), publier="1")
        pages = self.recu(self.bob).pages
        coins = [(450, 700), (50, 700), (50, 100), (450, 100)]
        for n, (page, (x, y)) in enumerate(zip(pages[1:], coins, strict=True), 2):
            trouves = []
            page.extract_text(visitor_text=lambda t, cm, tm, *_: t.strip() and trouves.append((t.strip(), Transformation(tm).transform(Transformation(cm)).ctm[4:])))
            with self.subTest(n):
                ((texte, (tx, ty)),) = trouves
                self.assertEqual(texte, str(n))
                self.assertLess(max(abs(tx - x), abs(ty - y)), 45)

    def test_manquantes_et_recueil(self):
        recueil = Recueil.objects.create(nom="Chants notés", sigle="CN", pages=5, fichier=pdf(pages=5, largeur=305))
        Reference.objects.create(recueil=recueil, chant=self.ave, numero="1", premiere=2, derniere=3)
        perdue = Partition.objects.create(chant=self.salve, pages=1, fichier="perdu.pdf")
        sans = Chant.objects.create(titre="Sans rien")
        self.composer(("", sans, "", ""), ("", self.salve, perdue, ""), ("", self.ave, self.ave.partition_set.get(), ""), publier="1")
        with self.assertLogs("repertoire.livret", "ERROR"):
            lu = self.recu(self.bob)
        self.assertEqual(self.largeurs(lu), [595, 305, 305])
        self.assertEqual(lu.pages[0].extract_text().count("Pas de partition"), 2)

    def test_fichier_abime_au_milieu(self):
        contenu = abime()
        refus = self.envoyer("chant_partition", self.ave.pk, fichier=SimpleUploadedFile("a.pdf", contenu))
        self.assertContains(refus, "pas un PDF lisible")
        p = self.partition(self.ave, 301)
        p.fichier.save("x", BytesIO(contenu))
        self.composer((self.entree, self.ave, p, ""), (self.envoi, self.salve, self.partition(self.salve, 303), ""), publier="1")
        with self.assertLogs("repertoire.livret", "ERROR"):
            self.assertEqual(self.largeurs(self.recu(self.bob)), [595, 303])

    def test_long_sommaire(self):
        p = self.partition(self.ave, 301)
        self.composer(*[(self.entree, self.ave, p, "x" * 200)] * 30, publier="1")
        lu = self.recu(self.bob)
        n = len(lu.pages) - 30
        self.assertGreater(n, 1)
        self.assertEqual(lu.get_destination_page_number(lu.outline[0]), n)
        self.assertIn(str(n + 1), lu.pages[0].extract_text())

    def test_qui_le_recoit(self):
        self.composer((self.entree, self.ave, self.partition(self.ave, 301), ""))
        self.entrer(self.bob)
        self.assertEqual(self.lire("programme_pdf", self.office.pk).status_code, 404)  # brouillon
        self.entrer(self.maitre)
        self.envoyer("programme_publier", self.office.pk)
        curieux = self.entrer(self.compte("x@exemple.org", "voir_planning"))
        self.assertContains(self.lire("office", self.office.pk), "Ave Maria")
        self.assertNotContains(self.lire("office", self.office.pk), "(PDF)")
        self.assertEqual(self.lire("programme_pdf", self.office.pk).status_code, 404)
        self.office.poste_set.create(fonction=self.orgue, personne=curieux)
        self.assertEqual(len(self.recu(curieux).pages), 2)

    def test_exterieur(self):
        passage = Exterieur.objects.create(nom="De passage")
        jeton = creer(Lien.Nature.EXTERIEUR, exterieur=passage)
        self.office.poste_set.create(fonction=self.orgue, exterieur=passage, confirme=True)
        self.partition(self.ave, 302, fonctions=[self.orgue])
        self.composer((self.entree, self.ave, self.partition(self.ave, 301), ""), publier="1")
        Lectures.objects.create(office=self.office, texte="Psaume 22")
        self.client.logout()
        self.assertContains(self.lire("acces", jeton), "Mes partitions (PDF)")
        Programme.objects.update(publie=False)
        page = self.lire("acces", jeton)
        self.assertContains(page, "Non publié")
        for secret in ("Ave Maria", "Psaume 22", "(PDF)"):
            self.assertNotContains(page, secret)
        self.assertEqual(self.lire("programme_pdf_lien", jeton, self.office.pk).status_code, 404)
        Programme.objects.update(publie=True)
        lu = PdfReader(BytesIO(b"".join(self.lire("programme_pdf_lien", jeton, self.office.pk).streaming_content)))
        self.assertEqual(self.largeurs(lu), [595, 302])

    def test_reglages_de_la_garde(self):
        self.composer((self.entree, self.ave, "", ""), publier="1")
        self.entrer(self.compte("t@exemple.org", "regler_repertoire"))
        self.envoyer("reglages_repertoire", taille_pdf=50, feuille_chants="a4", chante_recemment_semaines=8, bien_connu_fois=5, garde=["lieu"])
        instance = Instance.objects.get()
        self.assertEqual((instance.taille_pdf, "lieu" in instance.garde_sans, "auteurs" in instance.garde_sans), (50, False, True))
        self.assertEqual(instance.feuille_chants, "a4")
        self.assertNotIn("bob Test", self.recu(self.bob).pages[0].extract_text())


class RecueilPersonnalisePdfTests(LivretBase):
    def recueil(self, *lignes):
        objet = RecueilPersonnalise.objects.create(titre="Veillée", sous_titre="Livret du chœur", lieu="Chapelle")
        for ordre, (chant, partitions) in enumerate(lignes, 1):
            ChantRecueil.objects.create(recueil=objet, ordre=ordre, chant=chant).partitions.set(partitions)
        return objet

    def ouvrir(self, objet, **GET):
        reponse = self.lire("recueil_perso_pdf", objet.pk, **GET)
        self.assertEqual(reponse.status_code, 200)
        return PdfReader(BytesIO(b"".join(reponse.streaming_content)))

    def test_contenu_et_numeros(self):
        alto = self.partition(self.ave, 302, libelle="Alto", fonctions=[self.orgue])
        commune = self.partition(self.ave, 301, libelle="Chœur")  # la principale : en tête
        double = self.partition(self.salve, 303, pages=2)
        perso = self.partition(self.salve, 304, proprietaire=self.compte("autre@exemple.org"), etat="personnelle")
        objet = self.recueil((self.ave, [alto, commune]), (self.salve, [double, perso]))
        self.entrer(self.maitre)
        lu = self.ouvrir(objet)
        self.assertEqual(self.largeurs(lu), [595, 595, 301, 302, 303, 303])
        for texte in ("Veillée", "Livret du chœur", "Chapelle"):
            self.assertIn(texte, lu.pages[0].extract_text())
        self.assertIn("1 3Ave Maria 2 5Salve Regina", " ".join(lu.pages[1].extract_text().split()))  # rang, page, titre
        self.assertEqual([(o.title, lu.get_destination_page_number(o)) for o in lu.outline], [("Ave Maria", 2), ("Salve Regina", 4)])
        livret = self.ouvrir(objet, mode="booklet")  # page blanche avant la partition de deux pages
        self.assertEqual(self.largeurs(livret), [595, 595, 301, 302, 303, 303, 303])
        self.assertEqual(livret.get_destination_page_number(livret.outline[1]), 5)

    def test_trop_lourd(self):
        entiere = self.partition(self.ave, 301)
        scanne = Recueil.objects.create(nom="Scanné", sigle="S", fichier=pdf(pages=4), pages=4)
        extrait = Reference.objects.create(recueil=scanne, chant=self.salve, numero="1", premiere=2, derniere=3)
        page = Partition.objects.get(reference=extrait)
        objet = self.recueil((self.ave, [entiere]), (self.salve, [page]))
        self.entrer(self.maitre)
        total = entiere.fichier.size + scanne.fichier.size // 2  # deux pages sur quatre
        self.assertEqual(poids(objet, self.maitre), total)
        adresse = reverse("recueil_perso_pdf", args=[objet.pk])
        with mock.patch("repertoire.views.RECUEIL_MAX", total):
            self.assertContains(self.lire("recueil_perso", objet.pk), adresse)
            self.assertEqual(len(self.ouvrir(objet).pages), 5)
        with mock.patch("repertoire.views.RECUEIL_MAX", total - 1):
            lourd = self.lire("recueil_perso", objet.pk)
            self.assertContains(lourd, "Recueil trop lourd")
            self.assertNotContains(lourd, adresse)
            self.assertRedirects(self.client.get(adresse), reverse("recueil_perso", args=[objet.pk]))

    def test_fichier_referme(self):
        """Les pages se lisent une à une, et le fichier se referme après la dernière."""
        partition = Partition.objects.get(pk=self.partition(self.ave, 301, pages=2).pk)
        copie = assembler(pages(partition))
        self.assertTrue(partition.fichier.closed)
        self.assertEqual(self.largeurs(PdfReader(copie)), [301, 301])

    def test_modele_fichier_perdu_et_droits(self):
        perdue = self.partition(self.ave, 301)
        perdue.fichier.storage.delete(perdue.fichier.name)
        objet = self.recueil((self.ave, [perdue]))
        Instance.objects.update(couverture_recueil="Cahier « {titre} »")
        self.entrer(self.maitre)
        with self.assertLogs("repertoire.livret", "ERROR"):
            lu = self.ouvrir(objet)
        self.assertIn("Cahier « Veillée »", lu.pages[0].extract_text())
        self.assertIn("Partition illisible", lu.pages[1].extract_text())
        self.client.logout()
        self.assertEqual(self.lire("recueil_perso_pdf", objet.pk).status_code, 302)
        self.entrer(self.compte("sans@exemple.org"))
        self.assertEqual(self.lire("recueil_perso_pdf", objet.pk).status_code, 403)


class PartitionParDefautTests(LivretBase):
    def test_choix_droits_et_repli(self):
        premiere = self.partition(self.ave, 300, libelle="A")
        voulue = self.partition(self.ave, 301, libelle="B")
        self.assertEqual(partition_commune(self.ave), premiere)
        self.assertContains(self.lire("chant", self.ave.pk), reverse("partition_defaut", args=[voulue.pk]))
        self.envoyer("partition_defaut", voulue.pk, defaut="1")
        self.assertEqual(partition_commune(self.ave), voulue)
        ligne = Journal.objects.get(action="Modification : partition", detail__contains="par défaut")
        self.assertEqual((ligne.cible, ligne.detail), (str(voulue), "par défaut : non → oui"))
        sortie = BytesIO()
        export.ecrire(sortie, Chant.objects.filter(pk=self.ave.pk))
        [chant] = json.loads(zipfile.ZipFile(sortie).read("export.json"))["chants"]
        self.assertEqual([p["defaut"] for p in chant["partitions"]], [True, False])
        voulue.fonctions.add(self.orgue)  # réservée : la commune reste la première
        self.assertEqual(partition_commune(self.ave), premiere)
        voulue.delete()
        self.assertEqual(partition_commune(self.ave), premiere)
        self.entrer(self.bob)
        self.assertEqual(self.envoyer("partition_defaut", premiere.pk, defaut="1").status_code, 403)


class PartitionPartageeTests(LivretBase):
    """L'acclamation reprend la partition du psaume."""

    def setUp(self):
        super().setUp()
        self.psaume, self.acclamation = Moment.objects.get(nom="Psaume"), Moment.objects.get(nom="Acclamation de l'Évangile")

    def titres(self, lu):
        return [(o.title, lu.get_destination_page_number(o) + 1) for o in lu.outline]

    def test_reglage_du_moment(self):
        self.assertEqual(self.acclamation.partage, self.psaume)  # moments créés par l'application
        self.assertContains(self.lire("classement"), "Reprend la partition de « Psaume »")
        changer = lambda moment, partage: self.envoyer("moment_modifier", moment.pk, nom=moment.nom, partage=getattr(partage, "pk", ""))  # noqa: E731
        for moment, partage in ((self.envoi, self.envoi), (self.envoi, self.acclamation), (self.psaume, self.envoi)):
            self.assertContains(changer(moment, partage), "qui ne reprend pas lui-même")
        self.assertEqual(changer(self.envoi, self.entree).status_code, 302)
        self.assertEqual(Moment.objects.get(pk=self.envoi.pk).partage, self.entree)
        self.psaume.lignetype_set.all().delete()
        self.envoyer("moment_supprimer", self.psaume.pk)
        self.assertIsNone(Moment.objects.get(pk=self.acclamation.pk).partage)

    def test_propose_d_office(self):
        page = self.lire("programme_composer", self.office.pk)
        self.assertEqual([x.moment for x in page.context["lignes"] if x.partagee], [self.acclamation])
        self.assertContains(page, f'<option value="shared" data-partage="{self.psaume.pk}" selected>Même partition que « Psaume »</option>', html=True)
        ligne = lambda **p: self.lire("programme_ligne", self.office.pk, **p).context["ligne"]  # noqa: E731
        vide = {"song": "", "score": "", "text": "", "custom": ""}
        self.assertTrue(ligne(change="", moment=self.acclamation.pk, **vide).partagee)
        self.assertFalse(ligne(change="", moment=self.entree.pk, **vide).partagee)
        self.assertFalse(ligne(moment=self.acclamation.pk).partagee)  # second chant au même moment
        self.assertTrue(ligne(select=self.ave.pk, moment=self.acclamation.pk).partagee)
        sienne = self.partition(self.ave, 301)
        choisie = ligne(select=self.ave.pk, moment=self.acclamation.pk)
        self.assertEqual((choisie.partagee, choisie.partition), (False, sienne))
        choisie = ligne(change="", moment=self.acclamation.pk, **vide | {"song": self.ave.pk, "score": sienne.pk})
        self.assertEqual((choisie.partagee, choisie.partition), (False, sienne))

    def test_enregistrer(self):
        self.composer((self.psaume, self.ave, "", ""), (self.acclamation, "", "shared", ""), (self.entree, "", "shared", "x"))
        self.assertEqual([x.partagee for x in Ligne.objects.all()], [False, True, False])
        self.composer((self.psaume, self.ave, "", ""), (self.acclamation, "", "", ""), version=1)
        self.assertFalse(Ligne.objects.filter(partagee=True).exists())

    def test_imprimee_une_fois(self):
        commune = self.partition(self.ave, 301, pages=2)
        self.partition(self.ave, 302, fonctions=[self.orgue])
        fin = self.partition(self.salve, 303)
        self.composer(
            (self.psaume, self.ave, commune, ""), (self.acclamation, "", "shared", ""), (self.acclamation, self.salve, "shared", ""),
            (self.envoi, self.salve, fin, ""), publier="1",
        )  # fmt: skip
        lu = self.recu(self.maitre)
        self.assertEqual(self.largeurs(lu), [595, 301, 301, 303])
        self.assertEqual(
            self.titres(lu),
            [("Psaume – Ave Maria", 2), ("Acclamation de l'Évangile", 2), ("Acclamation de l'Évangile – Salve Regina", 2), ("Envoi – Salve Regina", 4)],
        )
        self.assertEqual(lu.pages[0].extract_text().count("Même partition que « Psaume »"), 2)
        self.assertEqual(self.largeurs(self.recu(self.bob)), [595, 302, 303])  # organiste : la sienne, pas la commune
        self.assertIn("Même partition", self.recu(self.bob, mode="cover").pages[0].extract_text())
        self.assertContains(self.lire("office", self.office.pk), "Même partition que « Psaume »", 2)
        self.assertEqual(self.lire("programme_pdf", self.office.pk, mode="sheet").status_code, 200)
        self.partition(self.salve, 304, proprietaire=self.ana, etat="personnelle")
        self.assertEqual(self.largeurs(self.recu(self.ana)), [595, 301, 301, 304, 304])  # sa partition passe avant la reprise
        commune.delete()
        self.assertEqual(self.largeurs(self.recu(self.maitre)), [595, 303])

    def test_livret_et_psaume_place_apres(self):
        seule, double = self.partition(self.salve, 301), self.partition(self.ave, 302, pages=2)
        self.composer((self.acclamation, "", "shared", ""), (self.entree, self.salve, seule, ""), (self.psaume, self.ave, double, ""), publier="1")
        lu = self.recu(self.maitre, mode="booklet")
        self.assertEqual(self.largeurs(lu), [595, 301, 302, 302, 302])  # une blanche avant la double page
        self.assertEqual([n for _t, n in self.titres(lu)], [4, 2, 4])

    def test_sans_psaume_rien_a_montrer(self):
        self.composer((self.psaume, "", "", ""), (self.acclamation, "", "shared", ""), (self.envoi, self.ave, "", ""), publier="1")
        self.assertEqual(self.largeurs(self.recu(self.bob)), [595])
        self.assertNotContains(self.lire("office", self.office.pk), "Même partition")

    def test_exterieur_et_curieux(self):
        passage = Exterieur.objects.create(nom="De passage")
        jeton = creer(Lien.Nature.EXTERIEUR, exterieur=passage)
        self.office.poste_set.create(fonction=self.orgue, exterieur=passage, confirme=True)
        reservee = self.partition(self.ave, 302, fonctions=[self.orgue])
        self.composer((self.psaume, self.ave, "", ""), (self.acclamation, "", "shared", ""), publier="1")
        self.assertEqual(self.largeurs(self.recu(self.ana)), [595])  # réservée à l'orgue : ni au psaume ni à l'acclamation
        self.assertNotIn(reservee, Partition.objects.visibles(self.ana))
        self.entrer(self.compte("x@exemple.org", "voir_planning"))
        self.assertEqual(self.lire("programme_pdf", self.office.pk).status_code, 404)
        self.client.logout()
        self.assertContains(self.lire("acces", jeton), "Même partition que « Psaume »")
        lu = PdfReader(BytesIO(b"".join(self.lire("programme_pdf_lien", jeton, self.office.pk).streaming_content)))
        self.assertEqual(self.largeurs(lu), [595, 302])

    def test_memes_pages_d_un_recueil(self):
        psautier = Recueil.objects.create(nom="Psautier", sigle="PS", pages=5, fichier=pdf(pages=5, largeur=305))
        for chant, premiere, derniere in ((self.ave, 2, 3), (self.salve, 3, 3)):
            Reference.objects.create(recueil=psautier, chant=chant, numero="1", premiere=premiere, derniere=derniere)
        psaume, acclamation = self.ave.partition_set.get(), self.salve.partition_set.get()
        self.composer((self.psaume, self.ave, psaume, ""), (self.acclamation, self.salve, acclamation, ""), publier="1")
        lu = self.recu(self.bob)
        self.assertEqual(self.largeurs(lu), [595, 305, 305])
        self.assertEqual([n for _t, n in self.titres(lu)], [2, 3])


class FeuilleChantsTests(ProgrammeBase):
    def test_tient_sur_une_page_tant_que_c_est_lisible(self):
        def dessiner(lignes):
            def une(e):
                pdf = feuille("x", "A4", 18, e)
                for _n in range(lignes):
                    pdf.ecrire("Ligne", 12)
                return pdf
            return sur_une_page(une).pages

        for lignes, pages in ((10, 1), (50, 1), (120, 3)):  # 50 : deux pages sans réduction
            lues = dessiner(lignes)
            self.assertEqual(len(lues), pages, lignes)
            self.assertEqual(round(lues[0].mediabox.width), 595)

    def test_formats_de_la_feuille(self):
        self.composer((self.entree, self.ave, "", "intro"), publier="1")
        self.entrer(self.maitre)
        for reglage, attendu in (("livret", [(842, 595)]), ("a4", [(595, 842)]), ("a5", [(420, 595)])):
            Instance.objects.update(feuille_chants=reglage)
            reponse = self.lire("programme_pdf", self.office.pk, mode="sheet")
            lu = PdfReader(BytesIO(b"".join(reponse.streaming_content)))
            self.assertEqual([(round(p.mediabox.width), round(p.mediabox.height)) for p in lu.pages], attendu, reglage)
            self.assertIn("Ave Maria", "".join(p.extract_text() for p in lu.pages))

    def pages_de_la_feuille(self):
        reponse = self.lire("programme_pdf", self.office.pk, mode="sheet")
        return [p.extract_text() for p in PdfReader(BytesIO(b"".join(reponse.streaming_content))).pages]

    def test_paroles_reservees_a_qui_telecharge(self):
        Chant.objects.filter(pk=self.ave.pk).update(paroles="Refrain")
        self.composer((self.entree, self.ave, "", ""), publier="1")
        Instance.objects.update(feuille_chants="a4")
        self.entrer(self.compte("sans@exemple.org", "voir_planning"))
        self.assertEqual(len(self.pages_de_la_feuille()), 1)
        self.entrer(self.maitre)
        self.assertEqual(len(self.pages_de_la_feuille()), 2)

    def test_paroles_apres_la_couverture(self):
        Chant.objects.filter(pk=self.ave.pk).update(paroles="**Refrain** : *ave* \\*\nseconde ligne\n\n" + "mot " * 80)
        self.composer((self.entree, self.ave, "", ""), (self.envoi, self.ave, "", ""), publier="1")
        self.entrer(self.maitre)
        Instance.objects.update(feuille_chants="a4")
        couverture, texte = self.pages_de_la_feuille()
        self.assertNotIn("Refrain", couverture)
        self.assertEqual((texte.count("Ave Maria"), texte.count("Refrain"), texte.count("mot")), (1, 1, 80))
        self.assertIn("Refrain : ave *\nseconde ligne", "\n".join(" ".join(x.split()) for x in texte.splitlines()))
        self.assertEqual(texte.count("*"), 1)  # seul l'astérisque échappé s'imprime
        Instance.objects.update(feuille_paroles=False)
        self.assertEqual(len(self.pages_de_la_feuille()), 1)

    def test_livret_avec_paroles(self):
        Chant.objects.filter(pk=self.ave.pk).update(paroles="\n\n".join(f"couplet{n}\n" + "la\n" * 8 + f"fin{n}" for n in range(12)))
        self.composer((self.entree, self.ave, "", ""), publier="1")
        self.entrer(self.maitre)
        Instance.objects.update(feuille_chants="a5")
        pages = self.pages_de_la_feuille()
        self.assertGreater(len(pages), 2)
        for n in range(12):  # aucun couplet coupé entre deux pages
            self.assertTrue(any(f"couplet{n}\n" in p and f"fin{n}" in p for p in pages), n)
        Instance.objects.update(feuille_chants="livret")
        faces = self.pages_de_la_feuille()
        self.assertEqual(len(faces), (len(pages) + 3) // 4 * 2)
        self.assertIn("couplet0", faces[1])  # la deuxième page est au verso de la couverture, à gauche


class LecturesTests(ProgrammeBase):
    def test_saisir_et_corriger(self):
        for texte in ("<b>Jn 15", "Psaume 22"):
            self.envoyer("programme_lectures", self.office.pk, texte=texte)
        self.assertEqual(Lectures.objects.get(office=self.office).texte, "Psaume 22")
        self.assertContains(self.lire("office", self.office.pk), "Psaume 22")

    def test_qui_les_voit(self):
        Lectures.objects.create(office=self.office, texte="Psaume 22")
        self.entrer(self.bob)
        self.assertNotContains(self.lire("office", self.office.pk), "Psaume 22")  # programme encore en brouillon
        self.assertEqual(self.envoyer("programme_lectures", self.office.pk, texte="x").status_code, 403)
        Programme.objects.create(office=self.office, publie=True)
        page = self.lire("office", self.office.pk)
        self.assertContains(page, "Psaume 22")
        self.assertNotContains(page, "Corriger")

    def reprendre(self, references="1re lecture : Xy 1"):
        with mock.patch("repertoire.programme.references_deduites", return_value=references) as deduire:
            reponse = self.client.post(reverse("programme_lectures", args=[self.office.pk]), {"aelf": 1}, headers={"HX-Request": "true"})
        self.assertEqual(reponse.status_code, 200)
        self.assertNotContains(reponse, 'hx-trigger="load"')  # jamais deux demandes de suite
        return reponse, deduire.called

    def test_references_d_aelf_preremplies(self):
        self.entrer(self.bob)  # affecté, sans droit de composer, programme en brouillon
        self.assertContains(self.lire("office", self.office.pk), 'hx-trigger="load"')
        self.assertContains(self.reprendre("")[0], "Références à préciser")
        self.assertFalse(Lectures.objects.exists())
        journal = Journal.objects.count()
        self.assertContains(self.reprendre()[0], "Xy 1")
        self.assertEqual(Journal.objects.count(), journal)
        page = self.lire("office", self.office.pk)
        self.assertContains(page, "Xy 1")
        self.assertNotContains(page, 'hx-trigger="load"')
        self.assertFalse(self.reprendre()[1])  # déjà là

    def test_references_d_aelf_suivent_l_office(self):
        self.reprendre()
        Office.objects.filter(pk=self.office.pk).update(debut=self.office.debut + timedelta(days=1), fin=self.office.fin + timedelta(days=1))
        page = self.lire("office", self.office.pk)
        self.assertNotContains(page, "Xy 1")
        self.assertContains(page, 'hx-trigger="load"')
        self.assertContains(self.reprendre("1re lecture : Xy 2")[0], "Xy 2")

    def test_une_saisie_n_est_jamais_ecrasee(self):
        self.reprendre()
        for texte in ("À la main", ""):
            self.envoyer("programme_lectures", self.office.pk, texte=texte)
            Office.objects.filter(pk=self.office.pk).update(celebration="nuit")
            self.assertFalse(self.reprendre()[1])
            self.assertEqual(Lectures.objects.get().texte, texte)

        def saisir(office):  # pendant que l'on attend AELF
            Lectures.objects.update_or_create(office=office, defaults={"texte": "Entre-temps", "aelf": ""})
            return "1re lecture : Xy 3"

        for ancienne in (False, True):
            Lectures.objects.all().delete()
            if ancienne:
                Lectures.objects.create(office=self.office, texte="Périmée", aelf="autre jour")
            with mock.patch("repertoire.programme.references_deduites", side_effect=saisir):
                self.envoyer("programme_lectures", self.office.pk, aelf=1)
            self.assertEqual(Lectures.objects.get().texte, "Entre-temps")

    def test_aelf_jamais_demande_par_un_lien_prive(self):
        passage = Exterieur.objects.create(nom="De passage")
        jeton = creer(Lien.Nature.EXTERIEUR, exterieur=passage)
        self.office.poste_set.create(fonction=self.orgue, exterieur=passage, confirme=True)
        Programme.objects.create(office=self.office, publie=True)
        self.client.logout()
        self.assertNotContains(self.lire("acces", jeton), 'hx-trigger="load"')
        with mock.patch("repertoire.programme.references_deduites") as deduire:
            self.assertEqual(self.envoyer("programme_lectures_lien", jeton, self.office.pk, aelf=1).status_code, 403)
        deduire.assert_not_called()


class SaisonTests(Base):
    def test_saisons(self):
        attendus = {
            "2026-11-28": "ordinaire",
            "2026-11-29": "avent",
            "2026-12-25": "noel",
            "2027-01-10": "noel",  # Baptême du Seigneur
            "2027-01-11": "ordinaire",
            "2027-02-09": "ordinaire",
            "2027-02-10": "careme",  # Cendres
            "2027-03-21": "sainte",  # Rameaux
            "2027-03-28": "paques",
            "2027-05-16": "paques",  # Pentecôte
            "2027-05-17": "ordinaire",
        }
        self.assertEqual({j: saison(date.fromisoformat(j)) for j in attendus}, attendus)
        self.assertEqual(set(attendus.values()), set(Temps.Saison.values))


class EnteteEtPeriodeTests(ProgrammeBase):
    def texte(self, contenu):
        return [p.extract_text() for p in PdfReader(BytesIO(contenu)).pages]

    def test_modele_d_en_tete(self):
        Instance.objects.update(nom="Paroisse Test", service="Équipe")
        image = BytesIO()
        Image.new("RGB", (60, 20), "red").save(image, "PNG")
        Instance.objects.get().logo.save("logo.png", SimpleUploadedFile("logo.png", image.getvalue()))
        self.composer((self.entree, self.ave, "", ""), publier="1")
        page = self.texte(b"".join(self.lire("programme_pdf", self.office.pk, mode="cover").streaming_content))[0]
        lu = PdfReader(BytesIO(b"".join(self.lire("programme_pdf", self.office.pk, mode="cover").streaming_content)))
        self.assertEqual(len(lu.pages[0].images), 1)
        for attendu in ("Équipe // Paroisse Test", "Programme des chants", "Messe"):
            self.assertIn(attendu, page)
        self.entrer(self.compte("t@exemple.org", "regler_repertoire"))
        self.envoyer("reglages_repertoire", taille_pdf=50, feuille_chants="a4", chante_recemment_semaines=8, bien_connu_fois=5, entete_programme="{inconnue}")
        self.assertEqual(Instance.objects.get().entete_programme, "")
        self.envoyer("reglages_repertoire", taille_pdf=50, feuille_chants="a4", chante_recemment_semaines=8, bien_connu_fois=5, couverture_recueil="{celebration}")
        self.assertEqual(Instance.objects.get().couverture_recueil, "")
        self.envoyer("reglages_repertoire", taille_pdf=50, feuille_chants="a4", chante_recemment_semaines=8, bien_connu_fois=5, entete_programme="Chants de {equipe}\r\nAu {lieu}\r\n{titre}")
        self.assertTrue(Instance.objects.get().entete_programme)
        self.entrer(self.maitre)
        for mode in ("cover", "sheet"):
            page = self.texte(b"".join(self.lire("programme_pdf", self.office.pk, mode=mode).streaming_content))[0]
            self.assertIn("Messe", page)
            self.assertNotIn("Programme des chants", page)
            self.assertNotIn("Au ", page)  # pas de lieu : la ligne disparaît
        Instance.objects.update(garde_sans=[])
        page = self.texte(b"".join(self.lire("programme_pdf", self.office.pk, mode="cover").streaming_content))[0]
        self.assertIn("Chants de Équipe // Paroisse Test", page)  # un modèle personnalisé garde l'équipe

    def test_en_tete_compact_sans_repetition(self):
        Instance.objects.update(nom="Paroisse Test", service="Équipe", langues_offices=True)
        Office.objects.filter(pk=self.office.pk).update(langues="FR IT")
        self.composer((self.entree, self.ave, "", ""), publier="1")
        jour = mock.Mock(nom=date_format(localtime(self.office.debut), "l j F").capitalize())
        with mock.patch("repertoire.livret.choix", return_value={"": jour}):
            page = self.texte(b"".join(self.lire("programme_pdf", self.office.pk, mode="cover").streaming_content))[0]
        self.assertIn("Paroisse Test", page)
        self.assertNotIn("bob Test", page)
        self.assertNotIn("(FR, IT)", page)
        self.assertIn("Italien", page)
        self.assertEqual(page.count(jour.nom), 1)

    def test_chaque_case_de_la_garde_agit(self):
        Instance.objects.update(nom="Paroisse Test", service="Équipe")
        image = BytesIO()
        Image.new("RGB", (60, 20), "red").save(image, "PNG")
        Instance.objects.get().logo.save("logo.png", SimpleUploadedFile("logo.png", image.getvalue()))
        Office.objects.filter(pk=self.office.pk).update(lieu=Lieu.objects.create(nom="Chapelle Haute"))
        Chant.objects.filter(pk=self.ave.pk).update(cote="COTE42")
        self.composer((self.entree, self.ave, "", ""), publier="1")

        def garde():
            contenu = b"".join(self.lire("programme_pdf", self.office.pk, mode="cover").streaming_content)
            page = PdfReader(BytesIO(contenu)).pages[0]
            return page.extract_text(), len(page.images)

        temoins = {"organisation": "Paroisse Test", "lieu": "Chapelle Haute", "celebration": "Fête Témoin", "auteurs": "COTE42"}
        with mock.patch("repertoire.livret.choix", return_value={"": mock.Mock(nom="Fête Témoin")}):
            page, images = garde()
            self.assertEqual(images, 1)
            for texte in temoins.values():
                self.assertIn(texte, page)
            self.assertEqual(set(GARDE), {"logo", *temoins})
            for case in GARDE:
                Instance.objects.update(garde_sans=[case])
                page, images = garde()
                self.assertEqual(images, int(case != "logo"), case)
                for autre, texte in temoins.items():
                    self.assertEqual(texte in page, autre != case, case)

    def test_rappel_de_publier_l_office(self):
        rappel = "Publiez l'office"
        Office.objects.filter(pk=self.office.pk).update(publie=False)
        self.entrer(self.maitre)
        self.assertNotContains(self.lire("office", self.office.pk), rappel)  # rien de prêt
        for preparer in (
            lambda: self.composer((self.entree, self.ave, "", ""), publier="1"),
            lambda: ProgrammePdf.objects.create(office=self.office, fichier=pdf(), pages=1),
        ):
            Programme.objects.all().delete()
            preparer()
            self.assertContains(self.lire("office", self.office.pk), rappel)
            self.assertEqual(self.lire("programme_pdf", self.office.pk).status_code, 404)
        Office.objects.filter(pk=self.office.pk).update(publie=True)
        self.assertNotContains(self.lire("office", self.office.pk), rappel)

    def test_rien_a_exporter_sans_programme_publie_et_saisi(self):
        adresse = reverse("programme_pdf", args=[self.office.pk])
        self.entrer(self.maitre)
        for lignes, publier, office_publie in (
            ([(self.entree, self.ave, "", "")], {}, True),  # brouillon
            ([(self.entree, "", "", "à choisir")], {"publier": "1"}, True),  # aucun chant
            ([(self.entree, self.ave, "", "")], {"publier": "1"}, False),  # office non publié
        ):
            Programme.objects.all().delete()
            Office.objects.filter(pk=self.office.pk).update(publie=office_publie)
            self.composer(*lignes, **publier)
            self.assertNotContains(self.lire("office", self.office.pk), adresse)
            for mode in ("", "cover", "sheet", "booklet"):
                self.assertEqual(self.lire("programme_pdf", self.office.pk, mode=mode).status_code, 404)
            dates = {"from": localdate(), "to": localdate() + timedelta(days=10)}
            self.assertContains(self.envoyer("programmes_periode", **dates), "Aucun programme")

    def test_periode_trop_lourde(self):
        self.entrer(self.maitre)
        ProgrammePdf.objects.create(office=self.office, fichier=pdf(), pages=1)
        with mock.patch("repertoire.views.PERIODE_MAX", 10):
            reponse = self.envoyer("programmes_periode", **{"from": localdate(), "to": localdate() + timedelta(days=10)})
        self.assertContains(reponse, "Choisissez une période plus courte")

    def test_periode_en_un_pdf(self):
        cache = self.creer_office(3, publie=False)
        brouillon, second = self.creer_office(4), self.creer_office(5)
        for office in (self.office, cache, second):
            self.composer((self.entree, self.ave, "", ""), office=office, publier="1")
        self.composer((self.envoi, self.salve, "", ""), office=brouillon)
        dates = {"from": localdate(), "to": localdate() + timedelta(days=10)}
        self.entrer(self.bob)
        reponse = self.envoyer("programmes_periode", **dates)  # rien à signaler à bob : ses offices seuls, tous repris
        pages = self.texte(b"".join(reponse.streaming_content))
        self.assertEqual(len(pages), 1)  # ni l'office non publié, ni le brouillon, ni celui où bob n'est pas attendu
        self.entrer(self.maitre)
        prevenu = self.envoyer("programmes_periode", omis="périmé", **dates)
        self.assertEqual(set(prevenu.context["omis"]), {cache, brouillon})
        pages = self.texte(b"".join(self.envoyer("programmes_periode", omis=prevenu.context["cle"], **dates).streaming_content))
        self.assertEqual(len(pages), 2)  # même pour le maître : ni office non publié, ni brouillon
        seuls = [self.texte(b"".join(self.lire("programme_pdf", o.pk, mode="cover").streaming_content)) for o in (self.office, second)]
        self.assertEqual(pages, sum(seuls, []))  # calendrier calculé une seule fois : mêmes célébrations
        vide = {"from": localdate() + timedelta(days=30), "to": localdate() + timedelta(days=31)}
        self.assertContains(self.envoyer("programmes_periode", **vide), "Aucun programme")
        autre = self.creer_office(6, type=TypeOffice.objects.create(nom="Procession", duree=30))
        self.composer((self.entree, self.ave, "", ""), office=autre, publier="1")
        cible = {**dates, "services": f"type={autre.type_id}"}
        self.assertEqual(len(self.texte(b"".join(self.envoyer("programmes_periode", **cible).streaming_content))), 1)
        self.assertContains(self.envoyer("programmes_periode", mine="on", **cible), "Aucun programme")
        self.client.logout()
        self.assertEqual(self.client.post(reverse("programmes_periode"), dates).status_code, 302)


class MakerTests(ProgrammeBase):
    def periode(self, **plus):
        du = localdate()
        return {"from": du.isoformat(), "to": (du + timedelta(days=27)).isoformat(), "services": f"type={self.messe.pk}"} | plus

    def ouvrir(self, office=None, demande=None):
        return self.client.get(reverse("maker_office", args=[(office or self.office).pk]), demande or self.periode())

    def poser(self, chant, version):
        donnees = {"version": version, "moment": [self.entree.pk], "song": [chant.pk], "score": [""], "text": [""], "custom": [""]}
        return self.client.post(reverse("maker_office", args=[self.office.pk]), donnees, headers={"HX-Request": "true"})

    def test_choix_des_offices_et_navigation(self):
        suite, loin = self.creer_office(5), self.creer_office(60)
        self.entrer(self.ana)  # compose le premier seulement
        reponse = self.client.get(reverse("maker"), self.periode())
        self.assertRedirects(reponse, f"{reverse('maker_office', args=[self.office.pk])}?{reponse.url.split('?')[1]}", fetch_redirect_response=False)
        self.assertEqual(self.ouvrir().context["total"], 1)
        self.assertEqual(self.ouvrir(suite).status_code, 404)  # ni vu ni composé
        suite.poste_set.create(fonction=self.chef, personne=self.ana)
        loin.poste_set.create(fonction=self.chef, personne=self.ana)
        page = self.ouvrir()
        self.assertEqual((page.context["total"], page.context["suivant"], page.context["precedent"]), (2, suite, None))
        coches = {"o": [loin.pk, self.office.pk]}  # sélection du planning : dans l'ordre des dates
        self.assertEqual(self.ouvrir(demande=coches).context["suivant"], loin)
        self.assertRedirects(self.client.get(reverse("maker")), f"{reverse('maker_office', args=[self.office.pk])}?", fetch_redirect_response=False)
        vide = self.periode(services=f"type={TypeOffice.objects.get(nom='Vêpres').pk}")
        self.creer_office(2, type=TypeOffice.objects.get(nom="Vêpres"))  # que Ana ne compose pas
        self.assertContains(self.client.get(reverse("maker"), vide), "Aucun office à préparer avec ces filtres")
        filtre = self.client.get(reverse("maker"), self.periode(), headers={"HX-Request": "true"})  # filtre changé sur la page vide
        self.assertTrue(filtre["HX-Redirect"].startswith(reverse("maker_office", args=[self.office.pk])))
        self.assertEqual(len(page.context["lignes"]), 13)  # trame du type
        self.assertContains(page, "data-cibler")
        self.assertFalse(Programme.objects.exists())  # ouvrir n'enregistre rien
        self.entrer(self.bob)  # ne compose nulle part
        self.assertEqual(self.client.get(reverse("maker")).status_code, 403)

    def test_brouillon_a_chaque_choix_sans_prevenir(self):
        self.entrer(self.ana)
        self.assertContains(self.poser(self.ave, 0), 'value="1"')
        self.assertContains(self.poser(self.salve, 1), 'value="2"')
        conflit = self.poser(self.ave, 1)  # version périmée : rien n'est écrasé
        self.assertContains(conflit, "entre-temps")
        self.assertContains(conflit, '<p id="maker-etat" role="status" class="message warning"')  # `maker.js` y reconnaît un échec
        self.assertEqual((Ligne.objects.get().chant, Programme.objects.get().publie), (self.salve, False))
        self.assertFalse(Notification.objects.filter(texte__startswith="Programme").exists())

    def test_programme_publie_pas_d_enregistrement_automatique(self):
        self.entrer(self.ana)
        self.composer((self.entree, self.ave, "", ""), publier="1")
        page = self.ouvrir()
        self.assertNotContains(page, 'hx-trigger="maker, submit"')
        self.assertContains(page, "seront alors prévenues")

    def test_ligne_et_recherche_du_volet(self):
        partition = Partition.objects.create(chant=self.ave, pages=1, fichier="x.pdf")
        ligne = self.lire("programme_ligne", self.office.pk, maker=1, select=self.ave.pk, moment=self.entree.pk)
        self.assertContains(ligne, "maker-plus")
        self.assertContains(ligne, 'name="song"', 1)  # une seule valeur par ligne et par colonne, sinon l'enregistrement est refusé
        for nom in ("moment", "score", "text", "custom"):
            self.assertContains(ligne, f'name="{nom}"', 1)
        self.assertContains(self.lire("programme_ligne", self.office.pk, moment=self.entree.pk), 'name="score"', 1)
        self.assertEqual(ligne.context["ligne"].partition, partition)
        self.assertContains(self.lire("programme_chercher", self.office.pk, maker=1, q="Ave"), f'data-poser="{self.ave.pk}"')
        self.assertNotContains(self.lire("programme_chercher", self.office.pk, q="Ave"), "data-poser")

    def test_entree_depuis_le_planning(self):
        self.entrer(self.compte("chef@exemple.org", "composer_programmes", "voir_planning"))
        self.assertContains(self.lire("planning", view="month", select=1), f'formaction="{reverse("maker")}"')

    def test_aides_du_volet(self):
        """Récent descendu, bien connu remonté ; l'écran de composition garde l'ordre des titres."""
        connu, neuf = Chant.objects.create(titre="Zacharie"), Chant.objects.create(titre="Neuf")
        for jours, chant in ((-400, connu), (-420, connu), (-440, connu), (-460, connu), (-480, connu), (-7, self.ave)):
            Programme.objects.create(office=self.creer_office(jours), publie=True).ligne_set.create(ordre=0, chant=chant)
        for chant in (connu, neuf, self.ave, self.salve):
            chant.moments.add(self.entree)
        chants = lambda **p: self.lire("programme_chercher", self.office.pk, moment=self.entree.pk, **p)  # noqa: E731
        self.assertEqual(list(chants().context["chants"]), [self.ave, neuf, self.salve, connu])
        self.assertNotContains(chants(), "Chanté récemment")
        page = chants(maker=1)
        self.assertEqual(list(page.context["chants"]), [connu, neuf, self.salve, self.ave])
        self.assertContains(page, "Chanté récemment", 1)
        self.assertContains(page, "Bien connu", 1)
        self.assertContains(page, "Chanté 5 fois, la dernière le")
        self.ave.temps.add(*temps_du_jour(self.office))  # moment et temps passent d'abord
        self.assertEqual(chants(maker=1).context["chants"][0], self.ave)

    def test_bonne_annee_d_abord(self):
        jour = jour_liturgique(self.office)
        recueil = Recueil.objects.create(nom="Psautier", sigle="PS")
        for chant, numero in ((self.ave, jour.nom), (self.salve, f"{jour.nom}, {jour.annee}")):
            Reference.objects.create(recueil=recueil, chant=chant, nature=Reference.Nature.CELEBRATION, numero=numero)
        self.assertEqual(list(Chant.objects.proposes(None, [], jour))[:2], [self.salve, self.ave])

    def test_programme_vide(self):
        self.composer((self.entree, None, None, ""))
        self.assertContains(self.lire("office", self.office.pk), "Pas encore de programme pour cet office.")

    def test_lectures_insecables(self):
        lectures = Lectures(texte="Psaume : Ps 30 (31), 3cd-4, 6.8a.9b, 17.20cd")
        self.assertEqual(lectures.affiche, "Psaume : Ps 30 (31), 3cd-4,\u00a06.8a.9b,\u00a017.20cd")

    def test_seuils_reglables(self):
        Programme.objects.create(office=self.creer_office(-70), publie=True).ligne_set.create(ordre=0, chant=self.ave)
        aides = lambda: [(c.recent, c.connu) for c in Chant.objects.filter(pk=self.ave.pk).avec_usage().proposes(None, [], jour_liturgique(self.office)).pour_reunion(self.office)]  # noqa: E731
        self.assertEqual(aides(), [(False, False)])
        Instance.objects.update(chante_recemment_semaines=20, bien_connu_fois=1)
        self.assertEqual(aides(), [(True, True)])
        reglage = Instance.objects.get()
        reglage.chante_recemment_semaines, reglage.bien_connu_fois = 0, 0
        with self.assertRaises(ValidationError) as refus:
            reglage.full_clean()
        self.assertLessEqual({"chante_recemment_semaines", "bien_connu_fois"}, set(refus.exception.message_dict))

    def test_notes_de_reunion_reservees_a_qui_compose(self):
        noter = lambda: self.client.post(reverse("maker_office", args=[self.office.pk]), {"meeting": " Orgue en panne "})  # noqa: E731
        self.entrer(self.ana)
        self.composer((self.entree, self.ave, "", ""), publier="1")
        avis = Notification.objects.count()
        self.assertContains(noter(), "Enregistré.")
        self.office.refresh_from_db()
        self.assertEqual((self.office.note_reunion, Programme.objects.get().version), ("Orgue en panne", 1))
        self.assertEqual(Notification.objects.count(), avis)
        self.assertFalse(Journal.objects.filter(detail__contains="Orgue en panne").exists())
        self.assertContains(self.ouvrir(), "Orgue en panne")
        self.assertNotContains(self.lire("office", self.office.pk), "Orgue en panne")
        self.assertNotContains(self.lire("programme_composer", self.office.pk), "Orgue en panne")
        for compte in (self.bob, self.compte("lecteur@exemple.org", "voir_planning", "voir_partitions")):  # voient l'office sans composer
            self.entrer(compte)
            self.assertEqual((self.ouvrir().status_code, noter().status_code), (403, 403))
            self.assertNotContains(self.lire("office", self.office.pk), "Orgue en panne")
        self.client.logout()
        exterieur = Exterieur.objects.create(nom="Zoé")
        self.office.poste_set.create(fonction=self.chef, exterieur=exterieur)
        jeton = creer(Lien.Nature.EXTERIEUR, exterieur=exterieur)
        for page in (reverse("acces", args=[jeton]), reverse("programme_composer_lien", args=[jeton, self.office.pk])):
            reponse = self.client.get(page)
            self.assertEqual(reponse.status_code, 200)
            self.assertNotContains(reponse, "Orgue en panne")
        self.assertEqual((self.ouvrir().status_code, noter().status_code), (302, 302))  # connexion demandée

    def test_lectures_a_la_demande_et_connecte(self):
        TypeOffice.objects.update(office_aelf="messes")
        adresse = reverse("office_lectures", args=[self.office.pk])
        self.entrer(self.ana)
        with mock.patch("planning.aelf.lire") as lire:
            self.assertContains(self.ouvrir(), f'hx-get="{adresse}"')
            lire.assert_not_called()
            lire.return_value = {"informations": {}, "messes": [{"nom": "Messe du jour", "lectures": [{"type": "lecture_1", "contenu": "<p>Texte inventé</p>"}]}]}
            panneau = self.client.get(adresse, headers={"HX-Request": "true"})
        self.assertContains(panneau, "Texte inventé")
        self.assertNotContains(panneau, "<body")
        self.assertIn("no-store", panneau["Cache-Control"])
        self.client.logout()
        self.assertEqual(self.client.get(adresse, headers={"HX-Request": "true"}).status_code, 302)

    def test_jour_et_offices_voisins(self):
        avant, brouillon, apres = self.creer_office(1), self.creer_office(3), self.creer_office(4)
        for office, publie in ((avant, True), (brouillon, False), (apres, True)):
            office.poste_set.create(fonction=self.orgue, personne=self.ana)
            Programme.objects.create(office=office, publie=publie).ligne_set.create(ordre=0, moment=self.entree, chant=self.salve)
        self.entrer(self.ana)
        semaine = mock.patch("repertoire.programme.nature", lambda jour: "semaine")  # ces offices suivent la date du jour
        semaine.start()
        self.addCleanup(semaine.stop)
        page = self.ouvrir()
        self.assertEqual([p.office for _t, p, _c in page.context["voisins"]], [avant, apres])  # pas le brouillon d'un autre
        self.assertEqual(page.context["chants_voisins"], [{"Entrée": "Salve Regina"}] * 2)
        self.assertContains(page, "Salve Regina", 2)
        self.assertContains(page, escape(page.context["jour"].nom))
        self.assertContains(page, page.context["temps"])
        self.entrer(self.compte("chef@exemple.org", "composer_programmes", "voir_planning"))
        self.assertEqual(self.ouvrir().context["voisins"][1][1].office, brouillon)

    def test_voisins_du_meme_type_et_du_meme_genre_de_jour(self):
        """Juin 2100 : les 6, 13, 20 et 27 sont des dimanches."""
        def le(jour, type_office=self.messe):
            debut = make_aware(datetime(2100, 6, jour, 10))
            office = Office.objects.create(type=type_office, debut=debut, fin=debut + timedelta(hours=1), publie=True)
            programme = Programme.objects.create(office=office)
            for n, chant in enumerate((self.ave, self.salve)):
                programme.ligne_set.create(ordre=n, moment=self.entree, chant=chant)
            return office

        dimanche, lundi, avant, apres, autre_lundi = le(13), le(14), le(6), le(27), le(7)
        le(20, TypeOffice.objects.get(nom="Vêpres"))
        proches = lambda office: [p and p.office for _t, p, _c in voisins(Acces(office, self.maitre))]  # noqa: E731
        self.assertEqual(proches(dimanche), [avant, apres])
        self.assertEqual(proches(lundi), [autre_lundi, None])

    def test_voisins_le_samedi_soir_compte_comme_un_dimanche(self):
        """Juin 2100 : les 6, 13 et 20 sont des dimanches."""
        def le(jour, **champs):
            debut = make_aware(datetime(2100, 6, jour, 18))
            office = Office.objects.create(type=self.messe, debut=debut, fin=debut + timedelta(hours=1), publie=True, **champs)
            Programme.objects.create(office=office).ligne_set.create(ordre=0, moment=self.entree, chant=self.ave)
            return office

        avant, samedi, dimanche, apres = le(6), le(12, celebration="anticipee"), le(13), le(20)
        le(14)
        proches = lambda office: [p and p.office for _t, p, _c in voisins(Acces(office, self.maitre))]  # noqa: E731
        self.assertEqual(proches(samedi), [avant, apres])
        self.assertEqual(proches(dimanche), [avant, apres])
        self.assertEqual(proches(apres)[0], dimanche)

    def test_copier_sur_les_offices_similaires(self):
        def le(heure, **champs):
            debut = make_aware(datetime(2100, 6, 13, heure))
            return Office.objects.create(**{"type": self.messe, "debut": debut, "fin": debut + timedelta(hours=1), "publie": True} | champs)

        source, vide, rempli = le(9), le(11), le(17)
        le(19, celebration="anticipee"), le(15, type=TypeOffice.objects.get(nom="Vêpres"))
        for office in (source, vide, rempli):
            office.poste_set.create(fonction=self.chef, personne=self.ana)
        le(20)  # ana n'y compose pas
        source.poste_set.create(fonction=self.orgue, personne=self.bob)
        self.entrer(self.ana)
        self.composer((self.entree, self.ave, "", ""), office=source)
        self.composer((self.entree, self.salve, "", ""), office=rempli)
        page = self.ouvrir(source)
        self.assertEqual([(o, o.rempli) for o in page.context["similaires"]], [(vide, False), (rempli, True)])
        self.assertContains(page, "Déjà rempli, sera remplacé")
        copier = lambda *coches: self.client.post(reverse("maker_office", args=[source.pk]), {"copy": "1", "similar": coches})  # noqa: E731
        chants = lambda o: [x.chant for x in Programme.objects.get(office=o).ligne_set.all()]
        copier(f"{vide.pk}:0", f"{rempli.pk}:0")  # version périmée pour le second
        self.assertEqual((chants(vide), chants(rempli), chants(source)), ([self.ave], [self.salve], [self.ave]))
        copier(f"{rempli.pk}:1")
        self.assertEqual(chants(rempli), [self.ave])
        self.entrer(self.bob)
        self.assertEqual(copier(f"{vide.pk}:1").status_code, 403)

    def test_voir_ouvre_la_partition_avec_le_lien_vers_la_fiche(self):
        partition = Partition.objects.create(chant=self.ave, pages=1, fichier="x.pdf", etat=Partition.Etat.PUBLIEE)
        self.entrer(self.maitre)
        page = self.lire("programme_chercher", self.office.pk, q="Ave", maker="1")
        self.assertContains(page, f'href="{reverse("partition", args=[partition.pk])}" data-lecteur=')
        self.assertContains(page, f'data-fiche="{reverse("chant", args=[self.ave.pk])}"')
        self.assertContains(self.ouvrir(), 'id="lecteur"')

    def test_etats_et_offices_complets_masques(self):
        partiel, fini, publie = self.creer_office(3), self.creer_office(4), self.creer_office(5)
        self.creer_office(-1).poste_set.create(fonction=self.chef, personne=self.ana)  # passé : jamais proposé
        for office in (partiel, fini, publie):
            office.poste_set.create(fonction=self.chef, personne=self.ana)
        self.composer((self.entree, self.ave, "", ""), (self.envoi, "", "", ""), office=partiel)
        self.composer((self.entree, self.ave, "", ""), (self.envoi, "", "", "Silence"), office=fini)
        self.composer((self.entree, self.ave, "", ""), office=publie, publier="1")
        self.entrer(self.ana)
        page = self.ouvrir(demande=self.periode(view="list"))
        self.assertEqual([(o, o.statut) for o in page.context["offices"]], [(self.office, "vide"), (partiel, "partiel")])
        for texte in ("Pas commencé", "Partiel 1/2", "Semaine du"):
            self.assertContains(page, texte)
        page = self.ouvrir(demande=self.periode(hide=0))
        self.assertEqual([o.statut for o in page.context["offices"]], ["vide", "partiel", "fini", "publie"])
        self.assertEqual((page.context["rang"], page.context["total"]), (1, 4))
        page = self.ouvrir(fini)  # complet mais ouvert : il garde sa place
        self.assertEqual([page.context[c] for c in ("rang", "total", "precedent", "suivant")], [3, 3, partiel, None])
        hors = self.ouvrir(fini, self.periode(services="type=0"))  # hors des filtres
        self.assertIsNone(hors.context["rang"])
        self.assertEqual(len(self.ouvrir(demande={"o": [fini.pk, publie.pk]}).context["offices"]), 2)  # cochés un par un : rien n'est masqué
        self.assertContains(self.poser(self.ave, 0), "innerHTML:.maker-avancement")

    def test_menu_replie_dans_composer_seulement(self):
        self.entrer(self.ana)
        page = self.ouvrir(demande=self.periode(view="single"))
        self.assertContains(page, '<body class="replie">')
        self.assertContains(page, 'data-menu="page"')  # le bouton du menu n'y change pas le réglage gardé
        self.assertNotIn("menu", page.cookies)
        self.assertNotContains(self.ouvrir(demande=self.periode(view="list")), '<body class="replie">')
        self.assertNotContains(self.lire("office", self.office.pk), 'data-menu="page"')

    def test_messe_entiere(self):
        kyrie, gloria, sanctus = (Moment.objects.get(nom=n) for n in ("Kyrie", "Gloria", "Sanctus"))
        k, g, s = (Chant.objects.create(titre=str(m), messe=messe) for m, messe in ((kyrie, "Messe d'été"), (gloria, "messe d'ete"), (sanctus, "Messe d'été")))
        for chant, moment in ((k, kyrie), (g, gloria), (s, sanctus)):
            chant.moments.add(moment)
        partition = Partition.objects.create(chant=k, pages=1, fichier="x.pdf")
        self.entrer(self.ana)
        self.assertEqual(self.ouvrir().context["messes"], ["Messe d'été"])
        donnees = {"version": 0, "moment": [kyrie.pk, gloria.pk], "song": ["", self.ave.pk], "score": ["", ""], "text": ["", "x"], "custom": ["", ""], "mass": "Messe d'été"}
        envoyer = lambda **p: self.client.post(reverse("maker_office", args=[self.office.pk]), donnees | p, headers={"HX-Request": "true"})  # noqa: E731
        page = envoyer()
        self.assertEqual([(x.chant, x.partition, x.texte) for x in page.context["lignes"]], [(k, partition, ""), (self.ave, None, "x")])
        self.assertEqual([page.context[c] for c in ("poses", "laisses", "absents")], [[kyrie], [gloria], [sanctus]])
        self.assertContains(page, "laissé tel quel")
        self.assertEqual([x.chant for x in envoyer(replace="1").context["lignes"]], [k, g])
        self.assertContains(envoyer(mass=""), "Choisissez un ordinaire de messe.")
        self.assertFalse(Programme.objects.exists())  # la page enregistre ensuite, comme tout autre choix

    def test_vues_liste_et_tableau(self):
        second = self.creer_office(5)
        self.composer((self.entree, self.ave, "", ""), office=second)
        second.poste_set.create(fonction=self.chef, personne=self.ana)
        self.entrer(self.ana)
        recap = self.client.get(reverse("maker_publier"), self.periode())
        self.assertContains(recap, "maker-tableau")
        self.assertContains(recap, "view=single&amp;moment=")
        self.assertContains(recap, "Ave")
        self.assertEqual(self.ouvrir().context["vue"], "single")
        self.assertContains(self.ouvrir(demande=self.periode(view="list")), "maker-liste")
        self.assertContains(self.ouvrir(), "maker-liste")
        self.assertNotIn("view=", self.ouvrir(demande=self.periode(view="list")).context["demande"])

    def test_recapitulatif_distingue_non_prevu_et_a_choisir(self):
        self.entrer(self.maitre)
        page = self.client.get(reverse("maker_publier"), self.periode())  # office jamais préparé : moments de son type
        cases = dict(page.context["rangees"])
        self.assertTrue(cases[str(self.entree)][0])
        self.assertContains(page, "à choisir")
        self.composer((self.entree, self.ave, "", ""))
        page = self.client.get(reverse("maker_publier"), self.periode())
        self.assertEqual(sum(bool(c[0]) for _nom, c in page.context["rangees"]), 1)
        self.assertContains(page, "non prévu ce jour")

    def test_recapitulatif_regroupe_les_offices_identiques_du_jour(self):
        debut = localtime(self.office.debut).replace(hour=8, minute=0)
        matin, soir = (Office.objects.create(type=self.messe, debut=d, fin=d + timedelta(hours=1), publie=True) for d in (debut, debut.replace(hour=18)))
        Office.objects.filter(pk=self.office.pk).delete()
        for office in (matin, soir):
            self.composer((self.entree, self.ave, "", ""), office=office)
            psaume, acclamation = Moment.objects.get(nom="Psaume"), Moment.objects.get(nom="Acclamation de l'Évangile")
            programme = Programme.objects.get(office=office)
            programme.ligne_set.create(ordre=1, moment=psaume, chant=self.ave)
            programme.ligne_set.create(ordre=2, moment=acclamation, partagee=True)  # la reprise n'empêche pas de regrouper
        self.entrer(self.maitre)
        adresse = f"{reverse('maker_publier')}?{urlencode(self.periode())}"
        [o] = self.client.get(adresse).context["offices"]
        self.assertEqual(o.groupe, [matin, soir])
        coche = ",".join(f"{x.pk}:{Programme.objects.get(office=x).version}" for x in o.groupe)
        self.client.post(adresse, {"p": [coche]})
        self.assertEqual(Programme.objects.filter(publie=True).count(), 2)
        Programme.objects.get(office=soir).ligne_set.update(texte="autre")
        self.assertEqual(len(self.client.get(adresse).context["offices"]), 2)
        form = self.client.get(reverse("maker_publier")).context["form"]  # sans période : une semaine
        self.assertEqual(form.cleaned_data["au"] - form.cleaned_data["du"], timedelta(days=6))

    def test_agenda_sans_passe(self):
        passe = self.creer_office(-3)
        self.entrer(self.maitre)
        page = self.client.get(reverse("maker_agenda"), {"from": (localdate() - timedelta(days=30)).isoformat(), "to": (localdate() + timedelta(days=30)).isoformat()})
        self.assertContains(page, f'name="o" value="{self.office.pk}"')
        self.assertNotContains(page, f'name="o" value="{passe.pk}"')
        self.entrer(self.bob)
        self.assertEqual(self.client.get(reverse("maker_agenda")).status_code, 403)

    def test_publication_groupee_un_seul_avis_et_droits(self):
        second, vide, autre = self.creer_office(5), self.creer_office(6), self.creer_office(7)
        for office in (self.office, second, autre):
            self.composer((self.entree, self.ave, "", ""), office=office)
        for office in (second, vide):
            office.poste_set.create(fonction=self.chef, personne=self.ana)
        for office in (self.office, second):
            office.poste_set.create(fonction=self.orgue, personne=self.bob)
        self.entrer(self.ana)  # ne compose pas `autre`
        adresse = f"{reverse('maker_publier')}?{urlencode(self.periode())}"
        page = self.client.get(adresse)
        self.assertEqual([o.pret for o in page.context["offices"]], [True, True, False])
        coches = [f"{o.pk}:{Programme.objects.get(office=o).version}" for o in (self.office, second, autre)]
        with avec_mail(), self.captureOnCommitCallbacks(execute=True):
            self.client.post(adresse, {"p": coches})
        self.assertEqual(set(Programme.objects.filter(publie=True).values_list("office", flat=True)), {self.office.pk, second.pk})
        self.assertEqual(Notification.objects.filter(destinataire=self.bob, genre=Notification.Genre.REPERTOIRE).count(), 1)
        self.assertEqual([m.to for m in mail.outbox].count([self.bob.email]), 1)
        self.assertFalse(Notification.objects.filter(destinataire=self.ana, genre=Notification.Genre.REPERTOIRE).exists())
        Programme.objects.filter(office=second).update(publie=False)
        self.client.post(adresse, {"p": [coches[1]]})  # version périmée
        self.assertFalse(Programme.objects.get(office=second).publie)
        self.entrer(self.bob)
        self.assertEqual(self.client.post(adresse, {"p": coches}).status_code, 403)

    def test_publier_du_planning_avec_les_programmes_termines(self):
        fini, partiel = self.creer_office(5, publie=False), self.creer_office(6, publie=False)
        self.composer((self.entree, self.ave, "", ""), office=fini)
        self.composer((self.entree, self.ave, "", ""), (self.envoi, "", "", ""), office=partiel)
        self.maitre.user_permissions.add(permission("publier_planning"))
        self.entrer(self.maitre)
        periode = {"from": localdate().isoformat(), "to": (localdate() + timedelta(days=10)).isoformat()}
        page = self.client.get(reverse("publier"), periode)
        self.assertContains(page, '<input type="checkbox" name="programmes" value="1"> Publier aussi 1 programme terminé')
        self.client.post(reverse("publier"), periode | {"nombre": 2, "programmes": "1"})
        self.assertEqual(list(Programme.objects.filter(publie=True).values_list("office", flat=True)), [fini.pk])
        # Office déjà publié, programme resté en brouillon : proposé même sans office à publier, et jamais sans la case.
        Office.objects.filter(pk=partiel.pk).update(publie=True)
        Programme.objects.update(publie=False)
        page = self.client.get(reverse("publier"), periode)
        self.assertContains(page, "Aucun brouillon à publier")
        self.assertContains(page, '<input type="checkbox" name="programmes" value="1" required> Publier aussi 1 programme terminé')
        self.assertContains(self.client.post(reverse("publier"), periode | {"nombre": 0}), "Cochez la case")
        self.assertFalse(Programme.objects.filter(publie=True).exists())
        self.assertNotContains(self.client.post(reverse("publier"), periode | {"nombre": 0, "programmes": "1"}, follow=True), "0 office")
        self.assertEqual(list(Programme.objects.filter(publie=True).values_list("office", flat=True)), [fini.pk])
        self.assertNotContains(self.client.get(reverse("publier"), periode), 'name="programmes"')
        Office.objects.filter(pk=partiel.pk).update(publie=False)
        # Sans le droit de publier un programme : ni case, ni publication même forcée.
        Programme.objects.update(publie=False)
        Office.objects.filter(pk=fini.pk).update(publie=False)
        self.bob.user_permissions.add(permission("publier_planning"), permission("voir_planning"))
        self.entrer(self.bob)
        self.assertNotContains(self.client.get(reverse("publier"), periode), 'name="programmes"')
        self.client.post(reverse("publier"), periode | {"nombre": 1, "programmes": "1"})
        self.assertFalse(Programme.objects.filter(publie=True).exists())

    def test_partition_reprise_compte_comme_saisie(self):
        psaume, acclamation = Moment.objects.get(nom="Psaume"), Moment.objects.get(nom="Acclamation de l'Évangile")
        programme = Programme.objects.create(office=self.office)
        programme.ligne_set.create(ordre=0, moment=psaume, chant=self.ave)
        programme.ligne_set.create(ordre=1, moment=acclamation, partagee=True)
        [o] = etats([Office.objects.get(pk=self.office.pk)])
        self.assertEqual((o.faits, o.complet, o.statut), (2, True, "fini"))
        programme.ligne_set.filter(ordre=0).update(chant=None)
        [o] = etats([Office.objects.get(pk=self.office.pk)])
        self.assertEqual((o.faits, o.complet), (0, False))

    def test_chef_par_sa_fonction(self):
        """Sans le droit « Composer les programmes » : le menu et la sélection du planning y mènent, pour ses offices."""
        self.ana.user_permissions.add(permission("voir_planning"))
        self.creer_office(3)
        self.entrer(self.ana)
        page = self.lire("planning", view="month", select=1)
        self.assertContains(page, f'href="{reverse("maker")}"')
        self.assertContains(page, f'formaction="{reverse("maker")}"')
        self.assertEqual(self.ouvrir().context["total"], 1)
        self.bob.user_permissions.add(permission("voir_planning"))
        self.entrer(self.bob)
        self.assertNotContains(self.lire("planning", view="month", select=1), reverse("maker"))


class RechercheParParolesTests(RepertoireBase):
    def setUp(self):
        super().setUp()
        self.chant = Chant.objects.create(titre="Ave", paroles="Sous l'abri de ta miséricorde,\nnous nous réfugions")

    def test_trouve_par_les_paroles_avec_un_extrait(self):
        for nom in ("chants", "chants_chercher", "recueil_perso_chercher"):
            with self.subTest(nom):
                self.assertContains(self.lire(nom, q="MISERICORDE"), "ta miséricorde, nous")
        self.assertNotContains(self.lire("chants_chercher", q="ave"), 'class="extrait"')
        self.assertContains(self.lire("repertoire_exporter", q="refugions"), "1 chant à exporter")
        trouve = chercher_chants(self.maitre, "refugions")["chants"][0]
        self.assertIn("réfugions", trouve["extrait"])

    def test_mots_plafonnes(self):
        # Onzième mot et suivants ignorés, répétitions comptées une fois.
        mots = " ".join(["ave"] * 12 + ["abri"] + [f"ave{n}" for n in range(20)])
        sql = str(Chant.objects.chercher(mots).query)
        self.assertIn("UNACCENT(ave7)", sql)
        self.assertNotIn("UNACCENT(ave8)", sql)
        self.assertFalse(Chant.objects.chercher("refugions", paroles=False))

    def test_fusion_par_recherche(self):
        double = Chant.objects.create(titre="Ave bis")
        page = self.lire("chant_fusionner", double.pk)
        self.assertContains(page, "field=vers&amp;exclude=%d" % double.pk)
        self.assertNotContains(page, '<select name="vers"')
        trouves = self.lire("chants_chercher", q="ave", field="vers", exclude=double.pk)
        self.assertContains(trouves, f'name="vers" value="{self.chant.pk}"')
        self.assertNotContains(trouves, f'value="{double.pk}"')
        self.assertContains(self.envoyer("chant_fusionner", double.pk, vers=self.chant.pk), "checked")



class LotTests(Base):
    """Actions en lot sur les listes (`vues_lot`)."""

    def setUp(self):
        super().setUp()
        self.entrer(self.compte("lot@example.org", "gerer_repertoire", "voir_partitions"))
        self.a, self.b = Chant.objects.create(titre="Un"), Chant.objects.create(titre="Deux")

    def lot(self, nom, ids, **donnees):
        return self.client.post(reverse(nom), {"ids": [o.pk for o in ids], **donnees}, follow=True)

    def test_ajouter_puis_retirer_avec_confirmation(self):
        moment = Moment.objects.create(nom="Lot entrée")
        self.lot("chants_lot", [self.a, self.b], action="ajouter", moment=moment.pk, messe="Lot")
        self.assertEqual(moment.chant_set.count(), 2)
        self.assertEqual(Chant.objects.filter(messe="Lot").count(), 2)
        self.lot("chants_lot", [self.a], action="retirer", moment=moment.pk)
        self.assertEqual(moment.chant_set.count(), 2)  # pas encore confirmé
        self.lot("chants_lot", [self.a], action="retirer", moment=moment.pk, confirme="1")
        self.assertEqual(list(moment.chant_set.all()), [self.b])

    def test_supprimer_compte_les_refus(self):
        perso = RecueilPersonnalise.objects.create(titre="Lot")
        ChantRecueil.objects.create(recueil=perso, ordre=1, chant=self.a)
        self.assertContains(self.lot("chants_lot", [self.a, self.b], action="supprimer"), 'name="confirme"')
        self.assertEqual(Chant.objects.count(), 2)
        reponse = self.lot("chants_lot", [self.a, self.b], action="supprimer", confirme="1")
        self.assertEqual(list(Chant.objects.all()), [self.a])
        self.assertContains(reponse, "encore utilisé")

    def test_archiver_demande_confirmation(self):
        self.assertContains(self.lot("chants_lot", [self.a], action="archiver"), 'name="confirme"')
        self.assertFalse(Chant.objects.filter(archive=True).exists())
        self.lot("chants_lot", [self.a], action="archiver", confirme="1")
        self.assertEqual(list(Chant.objects.filter(archive=True)), [self.a])

    def test_recueil_personnalise_sans_doublon(self):
        perso = RecueilPersonnalise.objects.create(titre="Lot")
        ChantRecueil.objects.create(recueil=perso, ordre=1, chant=self.a)
        self.lot("chants_lot", [self.a, self.b], action="perso", perso=perso.pk)
        self.assertEqual([x.chant for x in perso.chantrecueil_set.all()], [self.a, self.b])

    def test_annexe_impossible_ignoree(self):
        a, b, c = [Recueil.objects.create(nom=n, sigle=n) for n in ("LA", "LB", "LC")]
        Recueil.objects.filter(pk=b.pk).update(annexe_de=c)
        self.lot("recueils_lot", [a, c], action="annexe", annexe=b.pk)  # b est déjà une annexe
        self.assertFalse(Recueil.objects.filter(annexe_de=b).exists())

    def test_etiqueter_des_moments(self):
        moments = [Moment.objects.create(nom="Lot 1"), Moment.objects.create(nom="Lot 2")]
        self.lot("moments_lot", moments, action="ajouter", nouvelle="Lot étiquette")
        self.assertEqual(Etiquette.objects.get(nom="Lot étiquette").moment_set.count(), 2)

    def test_droits(self):
        self.entrer(self.compte("simple@example.org"))
        for nom in ("chants_lot", "recueils_lot", "moments_lot", "temps_lot", "types_lot"):
            self.assertEqual(self.client.post(reverse(nom), {"ids": [self.a.pk]}).status_code, 403, nom)
