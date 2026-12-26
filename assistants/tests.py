import json
import logging
from base64 import b64decode, b64encode, urlsafe_b64encode
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from io import BytesIO
from secrets import token_urlsafe
from unittest import skipUnless
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.db import connection
from django.test import Client, override_settings
from django.urls import reverse
from django.utils.timezone import localtime, make_aware, now
from fpdf import FPDF
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken
from PIL import Image, ImageDraw, ImageFont

from orgues.models import Orgue, Reservation
from orgues.tests import JOUR, OrguesBase
from planning.models import Absence, Candidature, Habitude, Office, Poste, TypeOffice
from planning.tests import AffectationBase
from repertoire.models import Chant, Lectures, Ligne, Moment, Partition, Programme, Recueil, Reference, Temps
from repertoire.paroles import ocr_possible
from repertoire.tests import RepertoireBase
from socle.droits import catalogue, code
from socle.export import exporter
from socle.liens import chemin_acces
from socle.models import Instance, Journal, Lieu, Notification
from socle.tests import MDP, Base

from . import mcp, oauth
from .acces import Acces, applications, purger
from .outils import OUTILS, ErreurOutil, outil

META = "io.modelcontextprotocol/"
ALPHA, STABLE = "0.2.0-alpha.10", "0.2.0"


def en_version(numero):
    return patch("socle.versions.ACTUELLE", numero)


class AvecMcp(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(en_version(ALPHA))
        Instance.objects.update(mcp=True, mcp_ecriture=True)
        self.enterContext(patch.dict(OUTILS))

    def admin(self, email):
        compte = self.compte(email)
        compte.is_superuser = True
        compte.save()
        return compte

    def jeton(self, compte, ecriture=False):
        clair = token_urlsafe(32)
        application, _cree = Application.objects.get_or_create(
            name="Mon assistant", redirect_uris="https://assistant.example/", client_type="public", authorization_grant_type="authorization-code",
        )
        AccessToken.objects.create(
            user=compte, application=application, token=clair, expires=now() + timedelta(hours=1), scope="read write" if ecriture else "read", resource=[settings.POINT_MCP],
        )
        return clair

    def direct(self, compte, nom, /, **arguments):
        """Un outil appelé sans passer par le jeton : un administrateur a tous les droits, un autre compte montre qu'ils sont contrôlés."""
        return mcp._appeler(Instance.objects.get(), Acces(compte, True, "Mon assistant"), {"name": nom, "arguments": arguments})

    def reussi(self, nom, /, **arguments):
        reponse = self.direct(self.chef, nom, **arguments)
        self.assertFalse(reponse["isError"], reponse["content"][0]["text"])
        return reponse["structuredContent"]

    def refuse_outil(self, nom, /, *extraits, **arguments):
        reponse = self.direct(self.chef, nom, **arguments)
        self.assertTrue(reponse["isError"])
        for extrait in extraits:
            self.assertIn(extrait, reponse["content"][0]["text"])

    def poster(self, jeton, message, **entetes):
        if jeton:
            entetes["Authorization"] = f"Bearer {jeton}"
        # Aucun cookie ni jeton CSRF : un vrai client n'en a pas.
        return Client(enforce_csrf_checks=True).post("/mcp", json.dumps(message), content_type="application/json", headers=entetes)

    def appeler(self, jeton, methode, **params):
        return self.poster(jeton, {"jsonrpc": "2.0", "id": 1, "method": methode, "params": params})

    def outil(self, jeton, nom, /, **arguments):
        return self.appeler(jeton, "tools/call", name=nom, arguments=arguments)

    def moderne(self, jeton, methode, entetes=None, version="2026-07-28", **params):
        params["_meta"] = {f"{META}protocolVersion": version, f"{META}clientCapabilities": {}}
        entetes = {"MCP-Protocol-Version": version, "Mcp-Method": methode} | ({"Mcp-Name": params["name"]} if "name" in params else {}) | (entetes or {})
        return self.poster(jeton, {"jsonrpc": "2.0", "id": "a", "method": methode, "params": params}, **entetes)


class ProtocoleTests(AvecMcp):
    def setUp(self):
        super().setUp()
        self.ana = self.admin("ana@exemple.org")
        self.cle = self.jeton(self.ana)

    def test_present_en_version_stable_pour_les_seuls_administrateurs(self):
        bob = self.compte("bob@exemple.org", "modifier_instance")
        cle_bob = self.jeton(bob)
        for version in (ALPHA, STABLE):
            with self.subTest(version), en_version(version):
                self.entrer(self.ana)
                self.assertEqual(self.appeler(self.cle, "tools/list").status_code, 200)
                self.assertEqual(self.client.get(reverse("reglages_experimental")).status_code, 200)
                self.assertContains(self.client.get(reverse("reglages")), reverse("reglages_experimental"))
                self.entrer(bob)
                self.assertEqual(self.appeler(cle_bob, "tools/list").status_code, 401)
                self.assertEqual(self.client.get(reverse("reglages_experimental")).status_code, 403)
                self.assertNotContains(self.client.get(reverse("reglages")), reverse("reglages_experimental"))

    def test_eteint_par_defaut(self):
        champs = {n: Instance._meta.get_field(n).default for n in ("mcp", "mcp_ecriture")}
        self.assertEqual(champs, {"mcp": False, "mcp_ecriture": False})
        Instance.objects.update(mcp=False)
        self.assertEqual(self.appeler(self.cle, "tools/list").status_code, 404)

    def test_transport(self):
        for methode in ("get", "delete", "put", "options"):
            reponse = getattr(self.client, methode)("/mcp")
            self.assertEqual((reponse.status_code, reponse["Allow"]), (405, "POST"), methode)
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.poster(self.cle, ping, Origin="https://ailleurs.example").status_code, 403)
        self.assertEqual(self.poster(self.cle, ping, Origin="null").status_code, 403)
        self.assertEqual(self.poster(self.cle, ping, Origin=settings.URL_PUBLIQUE).status_code, 200)
        self.assertEqual(self.poster(self.cle, ping, Host="ailleurs.example").status_code, 400)
        entete = {"Authorization": f"Bearer {self.cle}"}
        self.assertEqual(self.client.post("/mcp", "x", content_type="text/plain", headers=entete).status_code, 415)
        self.assertEqual(self.client.post("/mcp", {"a": "b"}, headers=entete).status_code, 415)
        for corps, code_attendu in [("{", -32700), ("[" * 100_000, -32700), ("[]", -32600), ("3", -32600), ('{"jsonrpc":"2.0","id":1}', -32600), ('{"jsonrpc":"2.0","id":null,"method":"ping"}', -32600)]:
            reponse = self.client.post("/mcp", corps, content_type="application/json", headers=entete)
            self.assertEqual((reponse.status_code, reponse.json()["error"]["code"]), (400, code_attendu), corps[:30])
        avis = self.poster(self.cle, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual((avis.status_code, avis.content), (202, b""))

    def test_client_a_poignee_de_main(self):
        reponse = self.appeler(self.cle, "initialize", protocolVersion="2025-11-25", capabilities={}, clientInfo={"name": "x", "version": "1"})
        resultat = reponse.json()["result"]
        self.assertEqual((resultat["protocolVersion"], resultat["serverInfo"]), ("2025-11-25", {"name": "lmp", "version": ALPHA}))
        self.assertNotIn("Mcp-Session-Id", reponse)
        self.assertEqual(reponse["Cache-Control"], "no-store")
        self.assertEqual(self.appeler(self.cle, "initialize", protocolVersion="1999-01-01").json()["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(self.appeler(self.cle, "ping").json(), {"jsonrpc": "2.0", "id": 1, "result": {}})
        liste = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        self.assertEqual({o["name"] for o in self.poster(self.cle, liste, **{"MCP-Protocol-Version": "2025-11-25"}).json()["result"]["tools"]}, {n for n, o in OUTILS.items() if not o.ecrit})
        refus = self.poster(self.cle, liste, **{"MCP-Protocol-Version": "1999-01-01"})
        self.assertEqual((refus.status_code, refus.json()["error"]["code"]), (400, -32022))
        self.assertEqual(self.appeler(self.cle, "resources/list").json()["error"]["code"], -32601)
        self.assertEqual(self.appeler(self.cle, "tools/call", name="inconnu").json()["error"]["code"], -32602)

    def test_client_moderne(self):
        resultat = self.moderne(self.cle, "server/discover").json()["result"]
        self.assertEqual(resultat["supportedVersions"], ["2026-07-28", "2025-11-25", "2025-06-18"])
        self.assertEqual((resultat["resultType"], resultat["capabilities"], resultat["cacheScope"]), ("complete", {"tools": {}}, "private"))
        self.assertEqual(resultat["_meta"][f"{META}serverInfo"]["name"], "lmp")
        liste = self.moderne(self.cle, "tools/list").json()["result"]
        self.assertEqual((liste["resultType"], liste["ttlMs"]), ("complete", 0))
        self.assertFalse(self.moderne(self.cle, "tools/call", name="mon_compte").json()["result"]["isError"])
        nom = "=?base64?" + b64encode(b"mon_compte").decode() + "?="
        self.assertEqual(self.moderne(self.cle, "tools/call", {"Mcp-Name": nom}, name="mon_compte").status_code, 200)
        for entetes, code_attendu in [({"Mcp-Method": "tools/list"}, -32020), ({"Mcp-Name": "voir_chant"}, -32020), ({"MCP-Protocol-Version": "2025-11-25"}, -32020), ({"Mcp-Name": "=?base64?*?="}, -32020)]:
            reponse = self.moderne(self.cle, "tools/call", entetes, name="mon_compte")
            self.assertEqual((reponse.status_code, reponse.json()["error"]["code"]), (400, code_attendu), entetes)
        ancienne = self.moderne(self.cle, "tools/list", version="1900-01-01")
        self.assertEqual((ancienne.status_code, ancienne.json()["error"]["data"]["requested"]), (400, "1900-01-01"))
        for methode in ("ping", "initialize", "resources/list"):
            self.assertEqual(self.moderne(self.cle, methode).status_code, 404, methode)
        sans_meta = self.poster(self.cle, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, **{"MCP-Protocol-Version": "2026-07-28"})
        self.assertEqual((sans_meta.status_code, sans_meta.json()["error"]["code"]), (400, -32602))


class AccesTests(AvecMcp):
    def setUp(self):
        super().setUp()
        self.ana = self.admin("ana@exemple.org")

    def refuse(self, jeton, statut=401):
        reponse = self.appeler(jeton, "ping")
        self.assertEqual(reponse.status_code, statut)
        return reponse

    def test_sans_jeton_valable(self):
        cle = self.jeton(self.ana)
        reponse = self.refuse("")
        self.assertEqual(reponse["WWW-Authenticate"], f'Bearer resource_metadata="{settings.URL_PUBLIQUE}/.well-known/oauth-protected-resource/mcp", scope="read write"')
        self.assertIn('error="invalid_token"', self.refuse("inconnu")["WWW-Authenticate"])
        # Ni la session du navigateur, ni une adresse ne remplacent l'en-tête.
        self.entrer(self.ana)
        ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        for adresse in ("/mcp", f"/mcp?access_token={cle}"):
            self.assertEqual(self.client.post(adresse, ping, content_type="application/json").status_code, 401)

    def test_second_facteur_et_accord_exiges(self):
        cle = self.jeton(self.ana)
        Instance.objects.update(double_auth="tous")
        self.assertEqual(self.appeler(cle, "ping").status_code, 200)  # le délai de 14 jours part de là
        self.ana.refresh_from_db()
        self.assertIsNotNone(self.ana.double_auth_depuis)
        type(self.ana).objects.update(double_auth_depuis=now() - timedelta(days=15))
        self.assertIn("double authentification", self.refuse(cle, 403).json()["error"]["message"])
        Instance.objects.update(double_auth="personne", accord_comptes=True)
        self.refuse(cle, 403)
        type(self.ana).objects.update(accord_donnees_le=now())
        self.assertEqual(self.appeler(cle, "ping").status_code, 200)

    def test_debit(self):
        cle = self.jeton(self.ana)
        with patch.object(mcp, "APPELS_MAX", 2), patch.object(mcp, "REFUS_MAX", 2):
            self.assertEqual([self.appeler(cle, "ping").status_code for _n in range(3)], [200, 200, 429])
            self.assertEqual([self.appeler("x", "ping").status_code for _n in range(3)], [401, 401, 429])
            cache.clear()
            self.assertEqual(self.appeler(cle, "ping").status_code, 200)


class OutilsTests(AvecMcp):
    def test_droits_a_chaque_appel(self):
        cle = self.jeton(self.admin("chef@exemple.org"))
        ana = self.compte("ana@exemple.org", "voir_partitions")
        chant = Chant.objects.create(titre="Ô filii", compositeur="Anonyme", paroles="Alléluia")
        trouve = self.outil(cle, "chercher_chants", texte="o FILII").json()["result"]
        self.assertEqual(trouve["structuredContent"]["chants"], [{"id": chant.pk, "titre": "Ô filii", "messe": "", "signature": "Anonyme", "references": []}])
        self.assertEqual(json.loads(trouve["content"][0]["text"]), trouve["structuredContent"])
        self.assertEqual(self.outil(cle, "voir_chant", id=chant.pk).json()["result"]["structuredContent"]["paroles"], "Alléluia")
        self.assertTrue(self.outil(cle, "voir_chant", id=chant.pk + 1).json()["result"]["isError"])
        self.assertFalse(self.direct(ana, "voir_chant", id=chant.pk)["isError"])
        self.assertTrue(self.direct(ana, "lister_offices", debut="2026-01-01", fin="2026-01-02")["isError"])
        ana.user_permissions.clear()  # retiré pendant que l'assistant est branché
        ana = type(ana).objects.get(pk=ana.pk)
        self.assertTrue(self.direct(ana, "voir_chant", id=chant.pk)["isError"])
        self.assertEqual([o.nom for o in mcp._offerts(Instance.objects.get(), Acces(ana, True, "x"))], ["mon_compte"])

    def test_offices_visibles(self):
        type_office = TypeOffice.objects.create(nom="Office d'essai", duree=60)
        jour = now().replace(hour=12)
        for titre, publie in (("Public", True), ("Brouillon", False)):
            Office.objects.create(type=type_office, titre=titre, debut=jour, fin=jour + timedelta(hours=1), publie=publie)
        ana = self.compte("ana@exemple.org", "voir_planning")
        dates = {"debut": jour.date().isoformat(), "fin": jour.date().isoformat()}
        self.assertEqual([o["nom"] for o in self.direct(ana, "lister_offices", **dates)["structuredContent"]["offices"]], ["Public"])
        for faux in ({"debut": "hier"}, {"fin": "2999-01-01"}, {"fin": "2000-01-01"}):
            self.assertTrue(self.direct(ana, "lister_offices", **dates | faux)["isError"], faux)

    def test_arguments_controles(self):
        cle = self.jeton(self.admin("ana@exemple.org"))
        for nom, arguments in [("voir_chant", {}), ("voir_chant", {"id": "1"}), ("voir_chant", {"id": True}), ("voir_chant", {"id": 0}), ("voir_chant", {"id": 2**70}), ("voir_chant", {"id": 1, "x": 1}), ("chercher_chants", {"texte": "a\0b"}), ("chercher_chants", {"texte": "a" * 201}), ("mon_compte", {"compte": 1})]:
            self.assertTrue(self.outil(cle, nom, **arguments).json()["result"]["isError"], (nom, arguments))
        self.assertEqual(self.outil(cle, "chercher_chants", page=9).json()["result"]["structuredContent"]["chants"], [])

    def ecrivain(self):
        @outil("Créer", "Essai", droit="repertoire.gerer_repertoire", ecrit=True, parametres={"titre": {"type": "string"}}, requis=["titre"])
        def creer(compte, titre):
            chant = Chant.objects.create(titre=titre)
            if titre == "refus":
                raise ErreurOutil("Non.")
            if titre == "panne":
                raise RuntimeError("détail secret")
            return {"id": chant.pk}

    def test_ecriture_gardee_et_journalisee(self):
        self.ecrivain()
        ana = self.admin("ana@exemple.org")
        lecture, ecriture = self.jeton(ana), self.jeton(ana, ecriture=True)
        bob = self.compte("bob@exemple.org")

        def offert(cle):
            return "creer" in [o["name"] for o in self.appeler(cle, "tools/list").json()["result"]["tools"]]

        self.assertEqual([offert(c) for c in (lecture, ecriture)], [False, True])
        refus = self.outil(lecture, "creer", titre="A")
        self.assertEqual(refus.status_code, 403)
        self.assertIn('error="insufficient_scope"', refus["WWW-Authenticate"])
        self.assertIn('scope="read write"', refus["WWW-Authenticate"])
        self.assertTrue(self.direct(bob, "creer", titre="A")["isError"])
        Instance.objects.update(mcp_ecriture=False)
        self.assertFalse(offert(ecriture))
        self.assertTrue(self.outil(ecriture, "creer", titre="A").json()["result"]["isError"])
        Instance.objects.update(mcp_ecriture=True, journal_niveau=Journal.Niveau.DEBUG)
        self.assertTrue(self.outil(ecriture, "creer", titre="refus").json()["result"]["isError"])
        with self.assertLogs("assistants.mcp", logging.ERROR):
            panne = self.outil(ecriture, "creer", titre="panne")
        self.assertEqual(panne.json()["error"]["code"], -32603)
        self.assertNotContains(panne, "secret")
        self.assertFalse(Chant.objects.exists())  # tout ce qui précède n'a rien écrit
        Journal.objects.all().delete()
        self.assertFalse(self.outil(ecriture, "creer", titre="B").json()["result"]["isError"])
        lignes = {(j.acteur, j.action, j.cible, j.detail) for j in Journal.objects.all()}
        self.assertIn((str(ana), "Écriture par un assistant", "Créer", "Mon assistant"), lignes)
        self.assertTrue(any(acteur == str(ana) and cible == "B" for acteur, _a, cible, _d in lignes))  # et l'inscription ordinaire

    def test_registre(self):
        droits = {code(p) for p in catalogue()} | {None}
        for o in OUTILS.values():
            self.assertIn(o.droit, droits, o.nom)
            self.assertLessEqual(set(o.schema["required"]), o.schema["properties"].keys(), o.nom)
        self.assertEqual([o.nom for o in OUTILS.values() if o.droit is None], ["mon_compte"])


class RepertoireTests(AvecMcp, RepertoireBase):
    """Chants, recueils et sommaire, sur un PDF inventé : trois pages de texte, une page scannée."""

    PAGES = ["Sommaire\n1 Le jardin vermeil page 2\n2 La rivière du soir page 3", "1. Le jardin vermeil du matin calme", "2. La rivière coule dans le soir tendre"]

    def setUp(self):
        super().setUp()
        self.chef = self.admin("chef@exemple.org")
        image = Image.new("L", (1240, 1754), 255)
        ImageDraw.Draw(image).text((150, 300), "Les oiseaux chantent dans le jardin", font=ImageFont.load_default(size=40), fill=0)
        document = FPDF()
        document.set_font("Helvetica", size=14)
        for texte in self.PAGES:
            document.add_page()
            document.multi_cell(0, 10, texte)
        document.add_page()
        document.image(image, x=0, y=0, w=210)
        self.recueil = Recueil.objects.create(nom="Chants du verger", sigle="CV", pages=4, fichier=ContentFile(bytes(document.output()), "x.pdf"))

    def test_ecriture_reservee(self):
        ecrits = {"creer_chant", "modifier_chant", "supprimer_chant", "creer_recueil", "modifier_recueil", "supprimer_recueil", "completer_sommaire", "corriger_sommaire", "retirer_du_sommaire"}
        ecrits |= {"creer_office", "modifier_office", "annuler_office", "publier_offices", "affecter_poste", "repondre_volontaire", "affecter_offices", "supprimer_offices"}
        ecrits |= {"composer_programme", "publier_programme", "traiter_demande_partition", "reserver_orgue", "modifier_reservation", "annuler_reservation", "traiter_demande_orgue"}
        self.assertEqual({o.nom for o in OUTILS.values() if o.ecrit}, ecrits)
        lecteur = self.compte("ana@exemple.org", "voir_partitions")
        appel = {"nom": "Autre", "sigle": "AU"}
        self.assertTrue(self.direct(lecteur, "creer_recueil", **appel)["isError"])
        self.assertFalse(self.direct(lecteur, "voir_sommaire", recueil=self.recueil.pk)["isError"])
        self.assertTrue(self.direct(self.compte("bob@exemple.org"), "lire_pages_recueil", recueil=self.recueil.pk, premiere=1)["isError"])
        self.assertEqual(self.outil(self.jeton(self.chef), "creer_recueil", **appel).status_code, 403)
        Instance.objects.update(mcp_ecriture=False)
        self.refuse_outil("creer_recueil", **appel)
        self.assertEqual(Recueil.objects.count(), 1)

    def test_sommaire_de_bout_en_bout(self):
        cle = self.jeton(self.chef, ecriture=True)

        def outil(nom, **arguments):
            return self.outil(cle, nom, **arguments).json()["result"]

        trouve = outil("lister_recueils")["structuredContent"]["recueils"][0]
        self.assertEqual((trouve["sigle"], trouve["pages"], trouve["lignes"]), ("CV", 4, 0))
        lu = outil("lire_pages_recueil", recueil=trouve["id"], premiere=1, nombre=3)
        self.assertIn("jardin vermeil", lu["structuredContent"]["pages"][0]["texte"])
        self.assertEqual(([p["page"] for p in lu["structuredContent"]["pages"]], lu["structuredContent"]["suite"]), ([1, 2, 3], 4))
        self.assertEqual([c["type"] for c in lu["content"]], ["text", "image", "image", "image"])
        self.assertEqual(Image.open(BytesIO(b64decode(lu["content"][1]["data"]))).format, "PNG")
        existant = Chant.objects.create(titre="La rivière du soir", paroles="Saisies")
        lignes = [{"numero": "1", "premiere": 2, "titre": "Le jardin vermeil", "langues": ["Français"]}, {"numero": "2", "premiere": 3, "derniere": 4, "titre": "La riviere du soir"}]
        refus = outil("completer_sommaire", recueil=trouve["id"], lignes=lignes)
        self.assertTrue(refus["isError"])
        self.assertIn(f"Ligne 2 : « La riviere du soir » ressemble à : {existant.pk} ", refus["content"][0]["text"])
        self.assertEqual((Chant.objects.count(), Reference.objects.count()), (1, 0))  # la ligne 1 est annulée aussi
        lignes[1] = {"numero": "2", "premiere": 3, "derniere": 4, "chant": existant.pk}
        posees = outil("completer_sommaire", recueil=trouve["id"], lignes=lignes)["structuredContent"]["lignes"]
        self.assertEqual([(p["numero"], p["premiere"], p["derniere"]) for p in posees], [("1", 2, 2), ("2", 3, 4)])
        cree = Chant.objects.get(titre="Le jardin vermeil")
        self.assertEqual((cree.langue, cree.partition_set.get().pages), ("Français", 1))
        self.assertIn("matin calme", cree.paroles)
        outil("corriger_sommaire", lignes=[{"id": posees[1]["id"], "nature": "reference", "numero": "2 bis", "premiere": 3}])
        relues = outil("voir_sommaire", recueil=trouve["id"])["structuredContent"]["lignes"]
        self.assertEqual([(l["numero"], l["titre"], l["premiere"], l["derniere"]) for l in relues], [("1", "Le jardin vermeil", 2, 2), ("2 bis", "La rivière du soir", 3, 3)])
        self.assertEqual(outil("retirer_du_sommaire", ids=[posees[0]["id"]])["structuredContent"], {"retirees": [posees[0]["id"]]})
        self.assertTrue(Chant.objects.filter(pk=cree.pk).exists())

    @skipUnless(ocr_possible(), "tesseract absent")
    def test_page_scannee(self):
        lu = self.reussi("lire_pages_recueil", recueil=self.recueil.pk, premiere=4, images=False)
        self.assertIn("oiseaux chantent", lu["pages"][0]["texte"])
        self.assertEqual((lu["pages"][0]["ocr"], len(lu["pages"]), lu["suite"]), (True, 1, None))

    def test_images_bornees(self):
        with patch("assistants.recueils.POIDS_MAX", 10):  # toujours une page au moins, sinon rien n'avancerait
            lu = self.reussi("lire_pages_recueil", recueil=self.recueil.pk, premiere=1)
        self.assertEqual((len(lu["pages"]), lu["suite"]), (1, 2))
        self.refuse_outil("lire_pages_recueil", "4", recueil=self.recueil.pk, premiere=5)
        self.refuse_outil("lire_pages_recueil", recueil=self.recueil.pk, premiere=1, nombre=5)
        self.refuse_outil("lire_pages_recueil", "PDF", recueil=Recueil.objects.create(nom="Papier", sigle="P").pk, premiere=1)

    def test_lignes_refusees(self):
        chant = Chant.objects.create(titre="Le verger")
        papier = Recueil.objects.create(nom="Papier", sigle="P")
        for recueil, ligne, extrait in [
            (self.recueil, {"numero": "1"}, "soit"),
            (self.recueil, {"numero": "1", "chant": chant.pk, "titre": "Autre"}, "soit"),
            (self.recueil, {"numero": "1", "chant": chant.pk + 1}, "introuvable"),
            (self.recueil, {"numero": "1 bis", "chant": chant.pk}, "numero"),
            (self.recueil, {"numero": "1", "chant": chant.pk, "premiere": 5}, "n'existent pas"),
            (self.recueil, {"numero": "1", "chant": chant.pk, "derniere": 2}, "premiere"),
            (self.recueil, {"numero": "1", "chant": chant.pk, "couleur": "bleu"}, "inconnu"),
            (self.recueil, {"chant": chant.pk}, "manquant"),
            (self.recueil, {"numero": "1", "auteur": "Anonyme"}, "titre"),
            (papier, {"numero": "1", "chant": chant.pk, "premiere": 1}, "PDF"),
        ]:
            with self.subTest(ligne):
                self.refuse_outil("completer_sommaire", extrait, recueil=recueil.pk, lignes=[ligne])
        meme = {"numero": "1", "chant": chant.pk}
        self.refuse_outil("completer_sommaire", "Ligne 2", recueil=self.recueil.pk, lignes=[meme, meme])
        jumeaux = [{"numero": n, "titre": "Kyrie des collines"} for n in ("1", "2")]
        self.refuse_outil("completer_sommaire", "ligne 1 de ce lot", recueil=self.recueil.pk, lignes=jumeaux)
        self.assertEqual((Chant.objects.count(), Reference.objects.count()), (1, 0))
        jumeaux[1]["nouveau"] = True
        self.reussi("completer_sommaire", recueil=self.recueil.pk, lignes=jumeaux)
        self.assertEqual(Chant.objects.filter(titre="Kyrie des collines").count(), 2)

    def test_celebration(self):
        ligne = {"nature": "celebration", "numero": "1er dimanche de l'Avent", "titre": "Psaume du verger"}
        self.reussi("completer_sommaire", recueil=self.recueil.pk, lignes=[ligne])
        self.assertEqual({t.saison for t in Chant.objects.get().temps.all()}, {"avent"})

    def test_fiche_d_un_chant(self):
        moment, temps = Moment.objects.first(), Temps.objects.first()
        fiche = {"titre": "Le verger", "auteur": "A. Dupré", "langues": ["Latin", "Français"], "moments": [moment.nom.upper()], "temps": [temps.nom], "paroles": "Un matin"}
        pk = self.reussi("creer_chant", **fiche)["id"]
        self.refuse_outil("creer_chant", str(pk), titre="Le Verger")
        self.refuse_outil("creer_chant", moment.nom, titre="Autre chose", moments=["Inexistant"])
        self.refuse_outil("creer_chant", "langue", titre="Autre chose", langues=["Martien"])
        self.reussi("modifier_chant", id=pk, compositeur="B. Martin", auteur_couplets="C. Petit", archive=True)
        chant = Chant.objects.get()
        self.assertEqual((chant.titre, chant.auteur, chant.auteur_couplets, chant.compositeur), ("Le verger", "A. Dupré", "C. Petit", "B. Martin"))
        self.assertEqual((chant.langue, chant.paroles, chant.archive), ("Français, Latin", "Un matin", True))
        self.assertEqual((list(chant.moments.all()), list(chant.temps.all())), ([moment], [temps]))
        self.reussi("modifier_chant", id=pk, temps=[], auteur_couplets="")
        chant.refresh_from_db()
        self.assertEqual((chant.auteur_couplets, chant.temps.count(), chant.archive), ("", 0, True))
        partition = Partition.objects.create(chant=chant, pages=1, fichier="x.pdf", proprietaire=self.compte("autre@exemple.org"))
        self.refuse_outil("supprimer_chant", "archiver", id=pk)
        partition.delete()
        self.reussi("supprimer_chant", id=pk)
        self.assertFalse(Chant.objects.exists())

    def test_recueil_utilise(self):
        neuf = self.reussi("creer_recueil", nom="Autre", sigle="AU")
        self.refuse_outil("modifier_recueil", "sigle", id=neuf["id"], sigle="CV")
        self.reussi("modifier_recueil", id=neuf["id"], categorie="Carnets")
        self.assertEqual(self.reussi("modifier_recueil", id=neuf["id"], nom="Autre carnet")["categorie"], "Carnets")  # gardée
        self.assertEqual(self.reussi("modifier_recueil", id=self.recueil.pk, nom="Vergers")["pages"], 4)
        self.assertEqual(self.reussi("modifier_recueil", id=neuf["id"], annexe_de=self.recueil.pk)["annexe_de"], self.recueil.pk)
        self.assertEqual(self.reussi("modifier_recueil", id=neuf["id"], nom="Autre carnet")["annexe_de"], self.recueil.pk)  # gardée
        self.assertIn(self.recueil.pk, [r["annexe_de"] for r in self.reussi("lister_recueils")["recueils"]])
        self.refuse_outil("modifier_recueil", "annexe", id=self.recueil.pk, annexe_de=neuf["id"])
        self.assertIsNone(self.reussi("modifier_recueil", id=neuf["id"], annexe_de=0)["annexe_de"])
        self.recueil.refresh_from_db()
        self.assertTrue(self.recueil.fichier)
        ligne = self.reussi("completer_sommaire", recueil=self.recueil.pk, lignes=[{"numero": "1", "premiere": 2, "titre": "Le verger"}])["lignes"][0]
        office = Office.objects.create(type=TypeOffice.objects.create(nom="Essai", duree=60), debut=now() + timedelta(days=1), fin=now() + timedelta(days=1, hours=1), publie=True)
        programme = Programme.objects.create(office=office, publie=True)
        Ligne.objects.create(programme=programme, ordre=1, chant_id=ligne["chant"], partition=Partition.objects.get())
        self.refuse_outil("retirer_du_sommaire", "malgre_programmes", ids=[ligne["id"]])
        self.refuse_outil("supprimer_chant", "utilisé", id=ligne["chant"])
        Office.objects.update(debut=now() - timedelta(days=1), fin=now() - timedelta(hours=20))  # passé : aucune confirmation n'y suffit
        self.refuse_outil("supprimer_recueil", "Le verger", id=self.recueil.pk, malgre_programmes=True)
        self.refuse_outil("corriger_sommaire", "gardez-en", lignes=[{"id": ligne["id"], "premiere": 0}])
        Office.objects.update(debut=now() + timedelta(days=1), fin=now() + timedelta(days=1, hours=1))
        self.reussi("supprimer_recueil", id=self.recueil.pk, malgre_programmes=True)
        self.assertEqual((Reference.objects.count(), Chant.objects.count()), (0, 1))


class MesseOutilsTests(AvecMcp, RepertoireBase):
    def test_messe_saisie_rendue_et_distinguant_les_homonymes(self):
        jeton = self.jeton(self.admin("chef@exemple.org"), ecriture=True)
        premier = self.outil(jeton, "creer_chant", titre="Kyrie", messe="Messe des anges").json()
        self.assertIn("Kyrie · Messe des anges", str(premier))
        self.assertIn("Kyrie · Messe du Jubilé", str(self.outil(jeton, "creer_chant", titre="Kyrie", messe="Messe du Jubilé").json()))
        self.assertIn("ressemble à", str(self.outil(jeton, "creer_chant", titre="Kyrie").json()))
        self.assertEqual(Chant.objects.count(), 2)


class PlanningOutilsTests(AvecMcp, AffectationBase):
    """Offices, affectations et programmes."""

    def setUp(self):
        super().setUp()
        self.chef = self.admin("chef@exemple.org")
        self.fonction = self.poste.fonction
        Notification.objects.all().delete()

    def dates(self):
        return [localtime(o.debut).strftime("%d/%m %H:%M") for o in Office.objects.order_by("debut")]

    def test_droits(self):
        simple = self.compte("eve@exemple.org", "voir_planning")
        self.assertFalse(self.direct(simple, "voir_office", id=self.office.pk)["isError"])
        for nom, arguments in [
            ("creer_office", {"type": self.messe.pk, "date": "2100-04-04", "heure": "10:00"}), ("modifier_office", {"id": self.office.pk, "titre": "Volé"}),
            ("annuler_office", {"id": self.office.pk, "annule": True}), ("publier_offices", {"offices": [self.office.pk]}),
            ("affecter_poste", {"poste": self.poste.pk, "personne": f"u{self.ana.pk}"}), ("apercu_suppression", {"offices": [self.office.pk]}),
            ("supprimer_offices", {"offices": [self.office.pk], "nombre": 1}), ("composer_programme", {"office": self.office.pk, "version": 0, "lignes": []}),
        ]:
            self.assertIn("droit", self.direct(simple, nom, **arguments)["content"][0]["text"], nom)
        Office.objects.update(publie=False)
        self.assertTrue(self.direct(simple, "voir_office", id=self.office.pk)["isError"])
        Instance.objects.update(mcp_ecriture=False)
        self.refuse_outil("supprimer_offices", "écriture", offices=[self.office.pk], nombre=1)
        self.assertEqual(Office.objects.get().titre, "")

    def test_lieux_lies(self):
        eglise, crypte = Lieu.objects.create(nom="Église"), Lieu.objects.create(nom="Crypte")
        eglise.occupe_aussi.add(crypte)
        self.assertIn({"id": eglise.pk, "nom": "Église", "occupe_aussi": [crypte.pk]}, self.reussi("reperes_planning")["lieux"])
        commun = {"type": self.messe.pk, "date": "2100-04-04", "heure": "09:00"}
        self.assertEqual(self.reussi("creer_office", **commun, lieu=eglise.pk)["avertissements"], [])
        cree = self.reussi("creer_office", **commun, lieu=crypte.pk)
        self.assertIn("déjà pris au même moment", cree["avertissements"][0])
        self.assertIn("Église", self.reussi("voir_office", id=cree["offices"][0]["id"])["lieu_deja_pris"])

    def test_creer_et_modifier(self):
        reperes = self.reussi("reperes_planning")
        self.assertIn({"id": self.fonction.pk, "nom": "Organiste"}, reperes["fonctions"])
        besoins = [{"fonction": self.fonction.pk, "nombre": 2}]
        crees = self.reussi("creer_office", type=self.messe.pk, date="2100-04-04", heure="09:00", repetition="semaine", occurrences=2, besoins=besoins, moments=["Entrée"])["offices"]
        self.assertEqual(self.dates(), ["07/03 10:30", "04/04 09:00", "11/04 09:00"])
        premier, second = (Office.objects.get(pk=o["id"]) for o in crees)
        self.assertEqual((premier.publie, premier.besoins()[self.fonction], premier.programme.ligne_set.get().moment.nom), (False, 2, "Entrée"))
        self.reussi("modifier_office", id=premier.pk, heure="08:00", note="Salle froide", suivants=True)
        self.assertEqual(self.dates(), ["07/03 10:30", "04/04 08:00", "11/04 08:00"])
        second.refresh_from_db()
        self.assertEqual((second.note, second.besoins()[self.fonction]), ("Salle froide", 2))
        self.refuse_outil("modifier_office", "date", id=premier.pk, date="demain")
        self.refuse_outil("modifier_office", "Clés possibles", id=premier.pk, celebration="jamais")
        self.refuse_outil("creer_office", "jusqu_au ou occurrences", type=self.messe.pk, date="2100-04-04", heure="09:00", repetition="semaine")
        self.refuse_outil("creer_office", "Fonction inconnue", type=self.messe.pk, date="2100-04-04", heure="09:00", besoins=[{"fonction": 99999, "nombre": 1}])
        self.assertEqual(self.reussi("publier_offices", offices=[premier.pk, self.office.pk]), {"publies": 1})
        self.reussi("annuler_office", id=premier.pk, annule=True, motif="Travaux")
        premier.refresh_from_db()
        self.assertEqual((premier.publie, premier.annule, premier.motif_annulation), (True, True, "Travaux"))

    def test_habitude_suivie_a_la_creation(self):
        Habitude.objects.create(personne=self.ana, fonction=self.fonction, type=self.messe, jour=6, heure=time(9), debut=date(2027, 1, 1))
        [cree] = self.reussi("creer_office", type=self.messe.pk, date="2100-04-04", heure="09:00")["offices"]
        self.assertTrue(Poste.objects.filter(office=cree["id"], personne=self.ana).exists())

    def test_affecter_un_poste(self):
        self.reussi("affecter_poste", poste=self.poste.pk, personne=f"u{self.ana.pk}")
        self.assertEqual(self.avis(self.ana), ["Votre présence est prévue : Messe, dimanche 7 mars 2100, 10:30"])
        vu = self.reussi("voir_office", id=self.office.pk)
        self.assertIn(f"u{self.ana.pk}", [p["personne"] for p in vu["postes"]])
        self.assertIn(str(self.ana), json.dumps(vu, ensure_ascii=False))
        self.assertNotIn("@", json.dumps(vu))
        self.refuse_outil("affecter_poste", "pas disponible", poste=self.poste.pk, personne=f"u{self.chef.pk}")  # sans cette fonction
        # Le déplacer là où cette personne est prise : refusé avec la raison donnée par la page, et rien ne change.
        [_o, autre] = self.creer("2100-03-14")
        self.reussi("affecter_poste", poste=autre.poste_set.get(fonction=self.fonction).pk, personne=f"u{self.ana.pk}")
        self.refuse_outil("modifier_office", "Retirez d'abord cette personne", id=autre.pk, date="2100-03-07")
        self.assertEqual(self.dates(), ["07/03 10:30", "14/03 10:30"])
        self.reussi("affecter_poste", poste=self.poste.pk, personne="")
        self.poste.refresh_from_db()
        self.assertIsNone(self.poste.titulaire)

    def test_volontaire(self):
        c = Candidature.objects.create(office=self.office, fonction=self.fonction, personne=self.ana)
        self.assertEqual([v["id"] for v in self.reussi("voir_office", id=self.office.pk)["volontaires"]], [c.pk])
        self.reussi("repondre_volontaire", id=c.pk, accepter=True)
        self.poste.refresh_from_db()
        self.assertEqual((self.poste.personne, self.poste.confirme), (self.ana, True))

    def test_affecter_en_masse(self):
        self.creer("2100-03-14")
        self.creer("2100-03-21")
        offices = list(Office.objects.order_by("debut"))
        debut = offices[1].debut - timedelta(hours=1)
        Absence.objects.create(personne=self.ana, debut=debut, fin=debut + timedelta(hours=3), etat=Absence.Etat.VALIDEE)
        choix = {"offices": [o.pk for o in offices], "fonction": self.fonction.pk}
        proposees = self.reussi("proposer_personnes", **choix)
        self.assertIn((f"u{self.ana.pk}", 2, 3), [(p["personne"], p["disponible"], p["sur"]) for p in proposees["personnes"]])
        self.assertNotIn("@", json.dumps(proposees))
        choix["personne"] = f"u{self.ana.pk}"
        apercu = self.reussi("apercu_affectation", **choix)
        self.assertEqual((apercu["nombre"], [o["possible"] for o in apercu["offices"]]), (2, [True, False, True]))
        tenus = Poste.objects.filter(personne=self.ana)
        self.assertFalse(tenus.exists())
        self.refuse_outil("affecter_offices", "nombre", **choix)  # sans aperçu
        self.refuse_outil("affecter_offices", "Refaire l'aperçu", nombre=3, **choix)
        self.assertFalse(tenus.exists() or Notification.objects.filter(destinataire=self.ana).exists())
        self.assertEqual(self.reussi("affecter_offices", nombre=2, **choix)["affectes"], 2)
        self.assertEqual(tenus.count(), 2)
        self.refuse_outil("apercu_affectation", "ne peut pas tenir", **choix | {"personne": f"u{self.chef.pk}"})

    def test_supprimer_en_masse(self):
        self.creer("2100-03-14")
        passe = Office.objects.create(type=self.messe, debut=now() - timedelta(days=2), fin=now() - timedelta(days=2, hours=-1))
        choix = {"offices": list(Office.objects.values_list("pk", flat=True))}
        apercu = self.reussi("apercu_suppression", **choix)
        self.assertEqual((apercu["nombre"], [o["id"] for o in apercu["gardes_car_passes"]]), (2, [passe.pk]))
        self.refuse_outil("supprimer_offices", "Refaire l'aperçu", nombre=3, **choix)
        self.assertEqual(Office.objects.count(), 3)
        self.assertEqual(self.reussi("supprimer_offices", nombre=2, **choix), {"supprimes": 2})
        self.assertEqual(Office.objects.get(), passe)

    def test_programme(self):
        entree = Moment.objects.get(nom="Entrée")
        chant, autre = Chant.objects.create(titre="Le jardin vermeil"), Chant.objects.create(titre="Au soir")
        chant.moments.add(entree)
        partition = Partition.objects.create(chant=chant, fichier="x.pdf", etat=Partition.Etat.PUBLIEE, pages=1)
        self.poste.affecter(self.ana)
        Lectures.objects.create(office=self.office, texte="Is 9, 1-6")
        self.assertEqual([c["id"] for c in self.reussi("proposer_chants", office=self.office.pk, moment="entrée")["chants"]], [chant.pk])
        self.assertEqual(self.reussi("voir_programme", office=self.office.pk)["version"], 0)
        lignes = [{"moment": "Entrée", "chant": chant.pk}, {"libre": "Procession", "texte": "Silence"}]
        self.assertEqual(self.reussi("composer_programme", office=self.office.pk, version=0, lignes=lignes)["version"], 1)
        self.assertTrue(self.direct(self.ana, "voir_programme", office=self.office.pk)["isError"])  # brouillon
        vu = self.reussi("voir_programme", office=self.office.pk)
        self.assertEqual([(x["moment"], x["libre"], x["titre"], x["partition"], x["texte"]) for x in vu["lignes"]], [("Entrée", "", "Le jardin vermeil", partition.pk, ""), ("", "Procession", "", 0, "Silence")])
        self.assertEqual(vu["lectures"], "Is 9, 1-6")
        Lectures.objects.update(aelf="reprises avant un changement de date")
        self.assertEqual(self.reussi("voir_programme", office=self.office.pk)["lectures"], "")
        self.refuse_outil("composer_programme", "entre-temps", office=self.office.pk, version=0, lignes=[])
        for fausse in ({"chant": 99999}, {"chant": autre.pk, "partition": partition.pk}, {"moment": "Inconnu"}, {}):
            self.refuse_outil("composer_programme", office=self.office.pk, version=1, lignes=[fausse])
        self.reussi("composer_programme", office=self.office.pk, version=1, lignes=vu["lignes"])  # rendu tel quel
        self.assertEqual(self.reussi("voir_programme", office=self.office.pk)["lignes"], vu["lignes"])
        self.reussi("publier_programme", office=self.office.pk, publie=True)
        self.assertIn("Programme des chants publié", self.avis(self.ana)[-1])
        self.assertFalse(self.direct(self.ana, "voir_programme", office=self.office.pk)["isError"])
        self.reussi("publier_programme", office=self.office.pk, publie=False)
        self.assertFalse(Programme.objects.get().publie)

    def test_demande_de_partition(self):
        p = Partition.objects.create(chant=Chant.objects.create(titre="Au soir"), fichier="y.pdf", etat=Partition.Etat.DEMANDEE, proprietaire=self.ana, pages=1)
        [demande] = self.reussi("lister_demandes_partition")["demandes"]
        self.assertEqual((demande["id"], demande["de"]), (p.pk, str(self.ana)))
        self.refuse_outil("traiter_demande_partition", "changé", id=p.pk, fichier="autre.pdf", accepter=True)
        self.reussi("traiter_demande_partition", id=p.pk, fichier=demande["fichier"], accepter=True)
        p.refresh_from_db()
        self.assertEqual(p.etat, Partition.Etat.PUBLIEE)
        self.assertEqual(self.avis(self.ana), ["Votre partition est publiée : Au soir"])


class OrguesOutilsTests(AvecMcp, OrguesBase):
    def setUp(self):
        super().setUp()
        self.chef = self.admin("patron@exemple.org")
        self.creneau = {"orgue": self.orgue.pk, "date": JOUR, "de": "14:00", "a": "16:00"}
        Orgue.objects.update(contact="facteur@exemple.org", consignes="Clé sous le banc")

    def demande(self, **champs):
        debut = make_aware(datetime.fromisoformat(f"{JOUR}T14:00"))
        contact = {"groupe": "Chœur du verger", "email": "choeur@exemple.org", "contact": "01 02 03 04 05", "publique": True}
        return Reservation.objects.create(orgue=self.orgue, debut=debut, fin=debut + timedelta(hours=2), **contact | champs)

    def test_reserver(self):
        r = self.reussi("reserver_orgue", **self.creneau, personne=f"u{self.ana.pk}")
        self.assertEqual((r["acceptee"], r["pour"]), (True, str(self.ana)))
        self.refuse_outil("reserver_orgue", "déjà pris", **self.creneau)
        modifiee = self.reussi("modifier_reservation", id=r["id"], de="15:00", note="Accord fait")
        self.assertEqual((modifiee["pour"], modifiee["note"], modifiee["debut"][11:16], modifiee["fin"][11:16]), (str(self.ana), "Accord fait", "15:00", "16:00"))
        bornes = {"debut": JOUR, "fin": JOUR}
        self.assertEqual([x["id"] for x in self.reussi("lister_reservations", **bornes)["reservations"]], [r["id"]])
        [vue] = self.direct(self.compte("eve@exemple.org", "voir_orgues"), "lister_reservations", **bornes)["structuredContent"]["reservations"]
        self.assertEqual((vue["pour"], "note" in vue), ("", False))  # sans le droit de savoir qui
        self.assertTrue(self.direct(self.bob, "annuler_reservation", id=r["id"])["isError"])
        self.assertTrue(self.direct(self.bob, "reserver_orgue", **self.creneau, personne=f"u{self.ana.pk}")["isError"])
        self.reussi("annuler_reservation", id=r["id"])
        self.assertFalse(Reservation.objects.exists())

    def test_reservations_du_lieu_qui_occupe(self):
        crypte = Lieu.objects.create(nom="Crypte")
        self.orgue.lieu.occupe_aussi.add(crypte)
        positif = Orgue.objects.create(nom="Positif", lieu=crypte)
        r = self.reussi("reserver_orgue", **self.creneau)
        self.refuse_outil("reserver_orgue", "déjà pris", **self.creneau | {"orgue": positif.pk})
        liste = self.reussi("lister_reservations", debut=JOUR, fin=JOUR, orgue=positif.pk)["reservations"]
        self.assertEqual([x["id"] for x in liste], [r["id"]])

    def test_demandes_sans_coordonnees_ni_email(self):
        self.regler(orgue_conflits=Instance.Conflits.BLOQUER)
        r = self.demande()
        liste = self.reussi("lister_demandes_orgue")
        self.assertEqual([(d["id"], d["pour"]) for d in liste["demandes"]], [(r.pk, "Chœur du verger")])
        with patch("orgues.views.envoyer") as envoyer:
            refus = self.direct(self.chef, "traiter_demande_orgue", id=r.pk, accepter=True, de="13:00")
            self.assertTrue(refus["isError"])  # hors de la plage demandée
            deplacee = self.reussi("modifier_reservation", id=r.pk, note="Vu")
            reponse = self.reussi("traiter_demande_orgue", id=r.pk, accepter=True, de="15:00")
            autre = self.reussi("traiter_demande_orgue", id=self.demande().pk, accepter=False, motif="Concert")
            annulee = self.reussi("annuler_reservation", id=r.pk)
        envoyer.assert_not_called()
        self.assertEqual((reponse["acceptee"], reponse["demandeur_a_prevenir"], autre["demandeur_a_prevenir"], annulee["demandeur_a_prevenir"]), (True, True, True, True))
        self.refuse_outil("traiter_demande_orgue", "déjà traitée", id=autre["id"], accepter=True)
        tout = json.dumps([liste, deplacee, reponse, autre, annulee, self.reussi("lister_orgues")], ensure_ascii=False)
        for secret in ("@", "01 02 03", "Clé sous le banc"):
            self.assertNotIn(secret, tout)

    def test_demande_deplacee(self):
        """En attente, la page affiche les coordonnées à la gestion : elles ne doivent pas suivre dans la réponse."""
        deplacee = self.reussi("modifier_reservation", id=self.demande().pk, de="15:00")
        self.assertTrue(deplacee["demandeur_a_prevenir"])
        self.assertNotIn("@", json.dumps(deplacee))

    def test_droits(self):
        r = self.demande()
        for nom, arguments in [("lister_demandes_orgue", {}), ("traiter_demande_orgue", {"id": r.pk, "accepter": True})]:
            self.assertTrue(self.direct(self.ana, nom, **arguments)["isError"])
        self.assertEqual(self.direct(self.ana, "lister_reservations", debut=JOUR, fin=JOUR)["structuredContent"]["reservations"], [])
        Instance.objects.update(mcp_ecriture=False)
        self.refuse_outil("traiter_demande_orgue", "écriture", id=r.pk, accepter=True)
        r.refresh_from_db()
        self.assertFalse(r.acceptee)


class ReglagesTests(AvecMcp):
    def test_administrateurs_seuls(self):
        ana = self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        self.assertEqual(self.client.post(reverse("reglages_experimental"), {"mcp": "on"}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("reglages")), "Assistants connectés (MCP)")
        ana.is_superuser = True
        ana.save()
        page = self.client.get(reverse("reglages_experimental"))
        self.assertContains(page, "Réservé aux administrateurs : eux seuls")
        self.assertNotContains(page, "dangereux")
        self.client.post(reverse("reglages_experimental"), {"csrfmiddlewaretoken": "x"})
        self.assertFalse(Instance.objects.get().mcp or Instance.objects.get().mcp_ecriture)
        self.client.post(reverse("reglages_experimental"), {"mcp": "on"})
        self.assertTrue(Instance.objects.get().mcp)

    def test_page_personnelle(self):
        self.entrer(self.compte("bob@exemple.org", "modifier_instance"))
        self.assertNotContains(self.client.get(reverse("profil")), reverse("assistants"))
        self.assertEqual(self.client.get(reverse("assistants")).status_code, 403)
        self.assertEqual(self.client.post(reverse("assistants_application_revoquer", args=[1])).status_code, 403)
        self.entrer(self.admin("ana@exemple.org"))
        self.assertContains(self.client.get(reverse("profil")), reverse("assistants"))
        self.assertContains(self.client.get(reverse("assistants")), settings.POINT_MCP)
        self.assertContains(self.client.get(reverse("assistants")), "Aucune application autorisée")
        Instance.objects.update(mcp=False)
        self.assertEqual(self.client.get(reverse("assistants")).status_code, 404)
        self.assertNotContains(self.client.get(reverse("profil")), reverse("assistants"))


class OAuthTests(AvecMcp):
    RETOUR = "https://assistant.example/retour"
    PREUVE = "p" * 64

    def setUp(self):
        super().setUp()
        self.ana = self.admin("ana@exemple.org")

    def enregistrer(self, **donnees):
        donnees = {"client_name": "Assistant", "redirect_uris": [self.RETOUR], "token_endpoint_auth_method": "none"} | donnees
        return Client(enforce_csrf_checks=True).post("/oauth/register/", json.dumps(donnees), content_type="application/json")

    def demande(self, client_id, /, **autres):
        defi = urlsafe_b64encode(sha256(self.PREUVE.encode()).digest()).decode().rstrip("=")
        params = {"response_type": "code", "client_id": client_id, "redirect_uri": self.RETOUR, "scope": "read write", "state": "etat", "code_challenge": defi, "code_challenge_method": "S256", "resource": settings.POINT_MCP}
        return {k: v for k, v in (params | autres).items() if v is not None}

    def page(self, client_id, /, **autres):
        return self.client.get("/oauth/authorize/?" + urlencode(self.demande(client_id, **autres)))

    def accepter(self, client_id, retouches=None, /, **autres):
        """Remplit la page d'accord comme le ferait un navigateur."""
        page = self.page(client_id, **autres)
        champs = {c.name: c.value() or "" for c in page.context["form"] if c.is_hidden}
        # Sans la requête dans l'adresse : seuls comptent les champs envoyés, retouchés ou non.
        return self.client.post("/oauth/authorize/", champs | {"allow": "1"} | (retouches or {}))

    def recu(self, reponse):
        return {k: v[0] for k, v in parse_qs(urlsplit(reponse["Location"]).query).items()}

    def echanger(self, client_id, code, /, **autres):
        donnees = {"grant_type": "authorization_code", "client_id": client_id, "code": code, "redirect_uri": self.RETOUR, "code_verifier": self.PREUVE, "resource": settings.POINT_MCP}
        return Client(enforce_csrf_checks=True).post("/oauth/token/", {k: v for k, v in (donnees | autres).items() if v is not None})

    def brancher(self, retouches=None):
        client_id = self.enregistrer().json()["client_id"]
        self.entrer(self.ana)
        return client_id, self.echanger(client_id, self.recu(self.accepter(client_id, retouches))["code"]).json()

    def test_ouvert_avec_le_connecteur_seulement(self):
        self.entrer(self.ana)

        def ferme():
            for adresse in ("/oauth/authorize/", "/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource/mcp"):
                self.assertEqual(self.client.get(adresse).status_code, 404, adresse)
            self.assertEqual(self.client.post("/oauth/token/").status_code, 404)
            self.assertEqual(self.enregistrer().status_code, 404)

        Instance.objects.update(mcp=False)
        ferme()

    def test_metadonnees(self):
        serveur = Client().get("/.well-known/oauth-authorization-server").json()
        ici = settings.URL_PUBLIQUE
        self.assertEqual(serveur["issuer"], ici)
        self.assertEqual({k: v for k, v in serveur.items() if k.endswith("_endpoint")}, {
            "authorization_endpoint": f"{ici}/oauth/authorize/", "token_endpoint": f"{ici}/oauth/token/", "registration_endpoint": f"{ici}/oauth/register/",
        })
        self.assertEqual((serveur["code_challenge_methods_supported"], serveur["response_types_supported"]), (["S256"], ["code"]))
        self.assertEqual(serveur["grant_types_supported"], ["authorization_code", "refresh_token"])
        self.assertFalse(serveur["client_id_metadata_document_supported"])
        self.assertTrue(serveur["authorization_response_iss_parameter_supported"])
        for adresse in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
            ressource = Client().get(adresse).json()
            self.assertEqual((ressource["resource"], ressource["authorization_servers"]), (f"{ici}/mcp", [ici]))

    def test_enregistrement(self):
        reponse = self.enregistrer(client_name="Assis\u202etant\n<b>", grant_types=["authorization_code", "refresh_token", "urn:x"])
        self.assertEqual(reponse.status_code, 201)
        self.assertEqual(reponse.json()["client_name"], "Assis tant <b>")
        self.assertNotIn("client_secret", reponse.json())
        application = Application.objects.get()
        self.assertEqual((application.skip_authorization, application.user, application.authorization_grant_type), (False, None, "authorization-code"))
        secret = self.enregistrer(token_endpoint_auth_method="client_secret_post").json()["client_secret"]
        self.assertFalse(Application.objects.filter(client_secret=secret).exists())  # gardé en empreinte
        for faux in ({"redirect_uris": []}, {"redirect_uris": "https://a.example"}, {"grant_types": ["client_credentials"]}, {"grant_types": ["password"]}, {"token_endpoint_auth_method": "private_key_jwt"}):
            cache.clear()
            self.assertEqual(self.enregistrer(**faux).status_code, 400, faux)
        self.assertEqual(Application.objects.count(), 2)
        cache.clear()
        with patch.object(oauth, "CLIENTS_MAX", 1):
            self.assertEqual([self.enregistrer().status_code for _n in range(2)], [201, 429])

    def test_adresses_de_retour(self):
        for bonne in ("https://a.example/x?y=1", "http://127.0.0.1:3000/cb", "http://localhost/cb"):
            self.assertTrue(oauth.redirection_admise(bonne), bonne)
        for fausse in (
            "http://a.example/", "http://localhost.a.example/", "http://127.0.0.1@a.example/", "https://a.example/#x", "https://*.example/", "javascript:alert(1)", "data:text/html,x",
            "cursor://x/y", "https://", "//a.example", "https://a.example;script-src/", "https://a.example/ https://b.example/", "https://a.example/\n", "http://[::1]/cb", "https://a.example:99999/", "https://é.example/", 3, None,
        ):
            self.assertFalse(oauth.redirection_admise(fausse), fausse)

    def test_connexion_puis_accord(self):
        client_id = self.enregistrer().json()["client_id"]
        reponse = self.page(client_id)
        self.assertTrue(reponse["Location"].startswith(reverse("connexion") + "?next=/oauth/authorize/"))
        self.entrer(self.ana)
        page = self.page(client_id, approval_prompt="auto")
        self.assertContains(page, "assistant.example")
        self.assertContains(page, str(self.ana))
        self.assertIn("form-action 'self' https://assistant.example;", page["Content-Security-Policy"] + ";")
        self.assertIn("no-store", page["Cache-Control"])
        self.assertEqual(page["X-Frame-Options"], "DENY")
        self.assertFalse(Grant.objects.exists())
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.ana)
        self.assertEqual(strict.post("/oauth/authorize/", self.demande(client_id) | {"allow": "1"}).status_code, 403)
        self.assertEqual(self.recu(self.accepter(client_id, {"allow": ""}))["error"], "access_denied")
        self.assertFalse(Grant.objects.exists())
        recu = self.recu(self.accepter(client_id))
        self.assertEqual((recu["state"], recu["iss"]), ("etat", settings.URL_PUBLIQUE))
        self.assertTrue(Journal.objects.filter(action="Assistant autorisé", cible="Assistant").exists())
        # Un second branchement redemande l'accord, même avec un accès en cours.
        self.echanger(client_id, recu["code"])
        self.assertEqual(self.page(client_id, approval_prompt="auto").status_code, 200)

    def test_second_facteur_avant_l_accord(self):
        client_id = self.enregistrer().json()["client_id"]
        self.entrer(self.ana)
        Instance.objects.update(double_auth="tous")
        type(self.ana).objects.update(double_auth_depuis=now() - timedelta(days=15))
        self.assertRedirects(self.page(client_id), reverse("double_auth_activer"), fetch_redirect_response=False)

    def test_demandes_refusees(self):
        client_id = self.enregistrer().json()["client_id"]
        self.entrer(self.ana)
        # Adresse de retour ou application inconnue : une page, jamais une redirection.
        for faux in ({"redirect_uri": self.RETOUR + "/"}, {"redirect_uri": "https://ailleurs.example/"}, {"client_id": "inconnu"}, {"resource": "https://ailleurs.example/mcp"}):
            reponse = self.page(client_id, **faux)
            self.assertEqual(reponse.status_code, 400, faux)
            self.assertContains(reponse, "Recommencez depuis l'assistant", status_code=400)
        for faux in ({"code_challenge": None, "code_challenge_method": None}, {"response_type": "token"}, {"scope": "admin"}):
            self.assertIn("error", self.recu(self.page(client_id, **faux)), faux)
        # Champs cachés retouchés après l'affichage : tout est revérifié à l'envoi.
        for faux in ({"code_challenge": ""}, {"code_challenge_method": "plain"}, {"redirect_uri": "https://ailleurs.example/"}, {"client_id": "inconnu"}, {"response_type": "token"}):
            reponse = self.accepter(client_id, faux)
            self.assertNotIn("ailleurs.example", reponse.headers.get("Location", ""), faux)
            self.assertNotIn("code=", reponse.headers.get("Location", ""), faux)
        self.assertFalse(Grant.objects.exists())
        self.accepter(client_id, {"resource": "https://ailleurs.example/"})
        self.assertEqual(Grant.objects.get().resource, [settings.POINT_MCP])
        # Preuve PKCE vidée dans le formulaire mais présente dans l'adresse : le code reste lié à celle-ci.
        Grant.objects.all().delete()
        demande = self.demande(client_id)
        self.client.post("/oauth/authorize/?" + urlencode(demande), demande | {"allow": "1", "code_challenge": "", "code_challenge_method": ""})
        self.assertEqual([(g.code_challenge, g.code_challenge_method) for g in Grant.objects.all()], [(demande["code_challenge"], "S256")])

    def test_port_local_exact(self):
        client_id = self.enregistrer(redirect_uris=["http://127.0.0.1:3000/cb"]).json()["client_id"]
        self.entrer(self.ana)
        self.assertEqual(self.page(client_id, redirect_uri="http://127.0.0.1:3000/cb").status_code, 200)
        self.assertEqual(self.page(client_id, redirect_uri="http://127.0.0.1:3001/cb").status_code, 400)

    def test_echange(self):
        client_id = self.enregistrer().json()["client_id"]
        self.entrer(self.ana)
        for faux in ({"code_verifier": "q" * 64}, {"code_verifier": None}, {"redirect_uri": "https://ailleurs.example/"}, {"resource": "https://ailleurs.example/mcp"}, {"client_id": self.enregistrer().json()["client_id"]}):
            code_recu = self.recu(self.accepter(client_id))["code"]
            reponse = self.echanger(client_id, code_recu, **faux)
            self.assertIn(reponse.status_code, (400, 401), faux)
        self.assertFalse(AccessToken.objects.exists())
        for echange in ("password", "client_credentials", "urn:ietf:params:oauth:grant-type:device_code", ""):
            self.assertEqual(self.echanger(client_id, "x", grant_type=echange).status_code, 400, echange)
        code_recu = self.recu(self.accepter(client_id))["code"]
        jetons = self.echanger(client_id, code_recu).json()
        self.assertEqual((jetons["scope"], jetons["expires_in"], jetons["token_type"]), ("read", 3600, "Bearer"))
        self.assertEqual(self.echanger(client_id, code_recu).status_code, 400)  # un code ne sert qu'une fois
        self.assertEqual(self.appeler(jetons["access_token"], "ping").status_code, 200)
        with connection.cursor() as c:  # la base ne contient aucun jeton utilisable
            c.execute("SELECT string_agg(a::text, ' ') FROM oauth2_provider_accesstoken a")
            self.assertNotIn(jetons["access_token"], c.fetchone()[0])
            c.execute("SELECT string_agg(r::text, ' ') FROM oauth2_provider_refreshtoken r")
            self.assertNotIn(jetons["refresh_token"], c.fetchone()[0])

    def test_portee_et_destinataire(self):
        _client, jetons = self.brancher({"ecriture": "on"})
        self.assertEqual(jetons["scope"], "read write")
        cle = jetons["access_token"]
        self.assertEqual(self.appeler(cle, "ping").status_code, 200)
        for destinataire in ([], ["https://ailleurs.example/mcp"], [settings.POINT_MCP, "https://ailleurs.example/mcp"]):
            AccessToken.objects.update(resource=destinataire)
            self.assertEqual(self.appeler(cle, "ping").status_code, 401, destinataire)
        AccessToken.objects.update(resource=[settings.POINT_MCP], expires=now())
        self.assertEqual(self.appeler(cle, "ping").status_code, 401)

    def test_renouvellement(self):
        client_id, jetons = self.brancher()

        def renouveler(jeton, **autres):
            return self.echanger(client_id, None, grant_type="refresh_token", redirect_uri=None, code_verifier=None, refresh_token=jeton, **autres)

        neufs = renouveler(jetons["refresh_token"]).json()
        self.assertEqual(self.appeler(neufs["access_token"], "ping").status_code, 200)
        self.assertEqual(self.appeler(jetons["access_token"], "ping").status_code, 401)
        self.assertEqual(renouveler(neufs["refresh_token"], scope="read write").status_code, 400)  # pas plus que l'accord
        self.assertEqual(renouveler(jetons["refresh_token"]).status_code, 400)  # rejoué : volé, tout tombe
        self.assertEqual(self.appeler(neufs["access_token"], "ping").status_code, 401)
        self.assertEqual(renouveler(neufs["refresh_token"]).status_code, 400)

    def test_retirer_une_application(self):
        client_id, jetons = self.brancher()
        self.assertEqual([a.name for a in applications(self.ana)], ["Assistant"])
        self.assertContains(self.client.get(reverse("assistants")), "Assistant")
        self.assertIn('"assistants_autorises": [\n    "Assistant"', exporter(self.ana))
        adresse = reverse("assistants_application_revoquer", args=[Application.objects.get().pk])
        self.entrer(self.admin("bob@exemple.org"))
        self.assertEqual(self.client.post(adresse).status_code, 404)  # pas le sien
        self.entrer(self.ana)
        Instance.objects.update(mcp=False)
        self.assertRedirects(self.client.post(adresse), reverse("profil"))  # réglage éteint : révoquer reste possible
        Instance.objects.update(mcp=True)
        self.assertEqual(self.appeler(jetons["access_token"], "ping").status_code, 401)
        self.assertFalse(RefreshToken.objects.exists() or AccessToken.objects.exists() or Grant.objects.exists())
        self.assertEqual(self.echanger(client_id, None, grant_type="refresh_token", refresh_token=jetons["refresh_token"]).status_code, 400)

    def test_compte_desactive_et_connecteur_eteint(self):
        _client, jetons = self.brancher()
        Instance.objects.update(mcp=False)
        self.assertEqual(self.appeler(jetons["access_token"], "ping").status_code, 404)
        Instance.objects.update(mcp=True)
        self.ana.is_active = False
        self.ana.save()
        self.assertFalse(RefreshToken.objects.exists() or AccessToken.objects.exists())

    def test_eteindre_le_connecteur_retire_tous_les_acces(self):
        client_id, jetons = self.brancher()
        Grant.objects.create(user=self.ana, application=Application.objects.get(), code="g", expires=now() + timedelta(hours=1), redirect_uri="https://assistant.example/", scope="read")
        self.entrer(self.admin("bob@exemple.org"))  # un autre administrateur que celui des accès
        adresse, eteint = reverse("reglages_experimental"), Journal.objects.filter(action="Connecteur MCP éteint")
        self.client.post(adresse, {"mcp": "on"})  # l'écriture seule change
        self.assertEqual((self.acces(), eteint.count()), ([1, 1, 1], 0))
        self.client.post(adresse, {"csrfmiddlewaretoken": "x"})
        self.assertEqual((self.acces(), eteint.count()), ([0, 0, 0], 1))
        self.client.post(adresse, {"mcp": "on"})
        self.assertEqual(self.appeler(jetons["access_token"], "ping").status_code, 401)
        self.assertEqual(self.echanger(client_id, None, grant_type="refresh_token", refresh_token=jetons["refresh_token"]).status_code, 400)

    def acces(self):
        return [modele.objects.count() for modele in (Grant, RefreshToken, AccessToken)]

    def test_reserve_aux_administrateurs(self):
        client_id, jetons = self.brancher()
        bob = self.entrer(self.compte("bob@exemple.org", "modifier_instance"))
        self.assertContains(self.page(client_id), "Seul un administrateur", status_code=403)
        self.assertEqual(self.client.post("/oauth/authorize/", self.demande(client_id) | {"allow": "1"}).status_code, 403)
        self.assertFalse(Grant.objects.filter(user=bob).exists())

        def renouveler():
            return self.echanger(client_id, None, grant_type="refresh_token", redirect_uri=None, code_verifier=None, refresh_token=jetons["refresh_token"])

        comptes = type(bob).objects.filter(pk=self.ana.pk)
        comptes.update(is_superuser=False)  # sans passer par `save` : contrôlé à chaque requête
        self.assertEqual(self.appeler(jetons["access_token"], "ping").status_code, 401)
        self.assertEqual(renouveler().status_code, 400)
        comptes.update(is_superuser=True)
        self.assertEqual(self.appeler(jetons["access_token"], "ping").status_code, 200)
        self.ana.is_superuser = False
        self.ana.save()
        self.assertEqual(self.acces(), [0, 0, 0])  # morts pour de bon

    def test_mot_de_passe_change(self):
        neuf = "nouveau-mot-de-passe-1"

        def par_le_profil():
            self.client.post(reverse("password_change"), {"old_password": MDP, "new_password1": neuf, "new_password2": neuf})

        def par_un_lien():  # mot de passe oublié, ou lien donné par un administrateur
            page = Client().get(chemin_acces(self.ana), follow=True)
            page.client.post(page.request["PATH_INFO"], {"new_password1": neuf, "new_password2": neuf})

        def par_la_commande():
            with patch("getpass.getpass", return_value=neuf):
                call_command("changepassword", self.ana.email, stdout=Mock())

        for changer in (par_le_profil, par_un_lien, par_la_commande):
            with self.subTest(changer.__name__):
                cache.clear()
                self.ana.set_password(MDP)
                self.ana.save()
                client_id, jetons = self.brancher()
                self.accepter(client_id)  # un code encore en attente
                self.assertTrue(all(self.acces()))
                changer()
                self.ana.refresh_from_db()
                self.assertTrue(self.ana.check_password(neuf))
                self.assertEqual(self.acces(), [0, 0, 0])
                self.assertEqual(self.appeler(jetons["access_token"], "ping").status_code, 401)

    def test_mot_de_passe_inchange(self):
        """Ni un simple enregistrement, ni l'empreinte renouvelée par Django à la connexion ne retirent un accès."""
        _client, jetons = self.brancher()
        self.ana.refresh_from_db()
        self.ana.save()
        ancienne = make_password(MDP, hasher="pbkdf2_sha1")
        type(self.ana).objects.filter(pk=self.ana.pk).update(password=ancienne)
        self.ana.refresh_from_db()
        self.assertTrue(self.ana.check_password(MDP))
        self.ana.refresh_from_db()
        self.assertNotEqual(self.ana.password, ancienne)
        self.assertEqual(self.appeler(jetons["access_token"], "ping").status_code, 200)

    def test_purge(self):
        self.brancher()
        self.enregistrer(client_name="Oubliée")
        Application.objects.update(created=now() - timedelta(days=8))
        self.assertEqual(purger(None, None), [])
        self.assertEqual([a.name for a in Application.objects.all()], ["Assistant"])

    def test_aucune_connexion_par_un_compte_exterieur(self):
        """Refus définitif de l'utilisateur : l'application donne des accès, elle n'en reçoit pas."""
        self.assertEqual(settings.AUTHENTICATION_BACKENDS, ["socle.droits.DroitsBackend"])
        self.assertFalse([m for m in settings.MIDDLEWARE if "oauth" in m.lower()])
        _client, jetons = self.brancher()
        entete = {"Authorization": f"Bearer {jetons['access_token']}"}
        self.assertIn(reverse("connexion"), Client().get(reverse("profil"), headers=entete)["Location"])  # hors du point MCP, un jeton n'ouvre rien


class DemonstrationTests(AvecMcp):
    @override_settings(DEMO=True)
    def test_rien_ne_passe(self):
        self.assertEqual(self.appeler(self.jeton(self.admin("ana@exemple.org")), "ping").status_code, 403)
