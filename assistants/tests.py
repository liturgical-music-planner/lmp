import json
import logging
from base64 import b64decode, b64encode, urlsafe_b64encode
from datetime import timedelta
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
from django.utils.timezone import now
from fpdf import FPDF
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken
from PIL import Image, ImageDraw, ImageFont

from planning.models import Office, TypeOffice
from repertoire.models import Chant, Ligne, Moment, Partition, Programme, Recueil, Reference, Temps
from repertoire.paroles import ocr_possible
from repertoire.tests import RepertoireBase
from socle.droits import catalogue, code
from socle.export import exporter
from socle.liens import chemin_acces
from socle.models import Instance, Journal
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

    def test_invisible_et_inactif_hors_alpha_et_beta(self):
        self.entrer(self.ana)
        for version, visible in [(ALPHA, True), ("0.2.0-beta.1", True), ("0.2.0-rc.1", False), (STABLE, False), ("", False)]:
            with self.subTest(version), en_version(version):
                attendu = 200 if visible else 404
                self.assertEqual(self.appeler(self.cle, "tools/list").status_code, attendu)
                self.assertEqual(self.client.get("/mcp").status_code, 405 if visible else 404)
                self.assertEqual(self.client.get(reverse("reglages_experimental")).status_code, attendu)
                self.assertEqual(self.client.get(reverse("ressource_mcp")).status_code, attendu)
                self.assertEqual("Fonctionnalités expérimentales" in self.client.get(reverse("reglages_general")).content.decode(), visible)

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
        self.assertEqual(trouve["structuredContent"]["chants"], [{"id": chant.pk, "titre": "Ô filii", "signature": "Anonyme", "references": []}])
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

    def reussi(self, nom, /, **arguments):
        reponse = self.direct(self.chef, nom, **arguments)
        self.assertFalse(reponse["isError"], reponse["content"][0]["text"])
        return reponse["structuredContent"]

    def refuse(self, nom, /, *extraits, **arguments):
        reponse = self.direct(self.chef, nom, **arguments)
        self.assertTrue(reponse["isError"])
        for extrait in extraits:
            self.assertIn(extrait, reponse["content"][0]["text"])

    def test_ecriture_reservee(self):
        ecrits = {"creer_chant", "modifier_chant", "supprimer_chant", "creer_recueil", "modifier_recueil", "supprimer_recueil", "completer_sommaire", "corriger_sommaire", "retirer_du_sommaire"}
        self.assertEqual({o.nom for o in OUTILS.values() if o.ecrit}, ecrits)
        lecteur = self.compte("ana@exemple.org", "voir_partitions")
        appel = {"nom": "Autre", "sigle": "AU"}
        self.assertTrue(self.direct(lecteur, "creer_recueil", **appel)["isError"])
        self.assertFalse(self.direct(lecteur, "voir_sommaire", recueil=self.recueil.pk)["isError"])
        self.assertTrue(self.direct(self.compte("bob@exemple.org"), "lire_pages_recueil", recueil=self.recueil.pk, premiere=1)["isError"])
        self.assertEqual(self.outil(self.jeton(self.chef), "creer_recueil", **appel).status_code, 403)
        Instance.objects.update(mcp_ecriture=False)
        self.refuse("creer_recueil", **appel)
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
        self.refuse("lire_pages_recueil", "4", recueil=self.recueil.pk, premiere=5)
        self.refuse("lire_pages_recueil", recueil=self.recueil.pk, premiere=1, nombre=5)
        self.refuse("lire_pages_recueil", "PDF", recueil=Recueil.objects.create(nom="Papier", sigle="P").pk, premiere=1)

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
                self.refuse("completer_sommaire", extrait, recueil=recueil.pk, lignes=[ligne])
        meme = {"numero": "1", "chant": chant.pk}
        self.refuse("completer_sommaire", "Ligne 2", recueil=self.recueil.pk, lignes=[meme, meme])
        jumeaux = [{"numero": n, "titre": "Kyrie des collines"} for n in ("1", "2")]
        self.refuse("completer_sommaire", "ligne 1 de ce lot", recueil=self.recueil.pk, lignes=jumeaux)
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
        self.refuse("creer_chant", str(pk), titre="Le Verger")
        self.refuse("creer_chant", moment.nom, titre="Autre chose", moments=["Inexistant"])
        self.refuse("creer_chant", "langue", titre="Autre chose", langues=["Martien"])
        self.reussi("modifier_chant", id=pk, compositeur="B. Martin", auteur_couplets="C. Petit", archive=True)
        chant = Chant.objects.get()
        self.assertEqual((chant.titre, chant.auteur, chant.auteur_couplets, chant.compositeur), ("Le verger", "A. Dupré", "C. Petit", "B. Martin"))
        self.assertEqual((chant.langue, chant.paroles, chant.archive), ("Français, Latin", "Un matin", True))
        self.assertEqual((list(chant.moments.all()), list(chant.temps.all())), ([moment], [temps]))
        self.reussi("modifier_chant", id=pk, temps=[], auteur_couplets="")
        chant.refresh_from_db()
        self.assertEqual((chant.auteur_couplets, chant.temps.count(), chant.archive), ("", 0, True))
        partition = Partition.objects.create(chant=chant, pages=1, fichier="x.pdf", proprietaire=self.compte("autre@exemple.org"))
        self.refuse("supprimer_chant", "archiver", id=pk)
        partition.delete()
        self.reussi("supprimer_chant", id=pk)
        self.assertFalse(Chant.objects.exists())

    def test_recueil_utilise(self):
        neuf = self.reussi("creer_recueil", nom="Autre", sigle="AU")
        self.refuse("modifier_recueil", "sigle", id=neuf["id"], sigle="CV")
        self.assertEqual(self.reussi("modifier_recueil", id=self.recueil.pk, nom="Vergers")["pages"], 4)
        self.recueil.refresh_from_db()
        self.assertTrue(self.recueil.fichier)
        ligne = self.reussi("completer_sommaire", recueil=self.recueil.pk, lignes=[{"numero": "1", "premiere": 2, "titre": "Le verger"}])["lignes"][0]
        office = Office.objects.create(type=TypeOffice.objects.create(nom="Essai", duree=60), debut=now() + timedelta(days=1), fin=now() + timedelta(days=1, hours=1), publie=True)
        programme = Programme.objects.create(office=office, publie=True)
        Ligne.objects.create(programme=programme, ordre=1, chant_id=ligne["chant"], partition=Partition.objects.get())
        self.refuse("retirer_du_sommaire", "malgre_programmes", ids=[ligne["id"]])
        self.refuse("supprimer_chant", "utilisé", id=ligne["chant"])
        Office.objects.update(debut=now() - timedelta(days=1), fin=now() - timedelta(hours=20))  # passé : aucune confirmation n'y suffit
        self.refuse("supprimer_recueil", "Le verger", id=self.recueil.pk, malgre_programmes=True)
        self.refuse("corriger_sommaire", "gardez-en", lignes=[{"id": ligne["id"], "premiere": 0}])
        Office.objects.update(debut=now() + timedelta(days=1), fin=now() + timedelta(days=1, hours=1))
        self.reussi("supprimer_recueil", id=self.recueil.pk, malgre_programmes=True)
        self.assertEqual((Reference.objects.count(), Chant.objects.count()), (0, 1))


class ReglagesTests(AvecMcp):
    def test_administrateurs_seuls(self):
        ana = self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        self.assertEqual(self.client.post(reverse("reglages_experimental"), {"mcp": "on"}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("reglages_general")), "Fonctionnalités expérimentales")
        ana.is_superuser = True
        ana.save()
        page = self.client.get(reverse("reglages_experimental"))
        self.assertContains(page, "Non stable et dangereux")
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

        with en_version(STABLE):
            ferme()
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
