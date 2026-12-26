"""Import d'un répertoire exporté (format : voir `export`). Ajoute ce qui manque, ne modifie rien d'existant, et sait se défaire.

Le zip est une donnée non fiable : nombre et tailles bornés avant lecture, aucun chemin du zip écrit sur le disque, chaque PDF
passe par `pdf.controler`, chaque valeur par son modèle.
"""

import hashlib
import json
import struct
import zipfile
import zlib
from contextlib import ExitStack, contextmanager
from shutil import copyfileobj
from tempfile import TemporaryFile

from django.core.exceptions import ValidationError
from django.core.files import File
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.translation import gettext as _
from pypdf import PdfReader

from planning.models import Fonction
from planning.noms import simple
from socle.journal import demandeur
from socle.models import Instance

from .export import FORMAT, MANIFESTE_MAX, NOMBRE_MAX, TAILLE_MAX, VERSION
from .models import Chant, ChantRecueil, Etiquette, Import, Ligne, Moment, Partition, Recueil, Reference, Temps, chemin, chemin_couverture, retirer
from .pdf import assembler, controler, sans_liens


IDENTITE = ("titre", *Chant.CREDITS, "cote")
CHAMPS = (*IDENTITE, "langue", "paroles", "note")
COUVERTURE_MAX = 15 * 1024**2  # comme à l'envoi (`ChampCouverture`)
ENTIER, RENVOI = (int, type(None)), (str, type(None))
SCHEMA = {
    "moments": [{"id": str, "nom": str, "etiquettes": [str], "reprend": RENVOI}],
    "temps": [{"id": str, "nom": str, "saison": str}],
    "recueils": [{"id": str, "nom": str, "sigle": str, "categorie": str, "fichier": RENVOI, "annexe_de": RENVOI, "couverture": RENVOI}],
    "chants": [
        dict.fromkeys(CHAMPS, str)
        | {
            "messe": str,
            "paroles_relevees": bool,
            "archive": bool,
            "moments": [str],
            "temps": [str],
            "references": [{"recueil": str, "nature": str, "numero": str, "premiere": ENTIER, "derniere": ENTIER}],
            "partitions": [{"libelle": str, "note": str, "fonctions": [str], "fichier": RENVOI, "reference": ENTIER, "defaut": bool}],
        }
    ],
}


def conforme(valeur, modele):
    """Mêmes clés et mêmes types que `modele` ; une clé en plus est ignorée."""
    if isinstance(modele, dict):
        return isinstance(valeur, dict) and all(c in valeur and conforme(valeur[c], m) for c, m in modele.items())
    if isinstance(modele, list):
        return isinstance(valeur, list) and all(conforme(v, modele[0]) for v in valeur)
    if type(valeur) is str:
        valeur.encode()  # un demi-caractère (« \\ud800 ») lève une ValueError ; la base refuserait aussi le caractère nul
        if "\0" in valeur:
            return False
    return type(valeur) in (modele if isinstance(modele, tuple) else (modele,))


@contextmanager
def illisible():
    try:
        yield
    except (zipfile.BadZipFile, zlib.error, LookupError, ValueError, RuntimeError, EOFError):
        raise ValidationError(_("Ce fichier n'est pas un export du répertoire, ou il est abîmé."))


def ouvrir(fichier):
    """Le zip, si sa table des matières reste raisonnable : `zipfile` la charge entière en mémoire."""
    trop = ValidationError(_("Ce fichier est trop gros : 2 Go et 10 000 fichiers au plus. Exportez le répertoire en plusieurs fois, avec les filtres."))
    if fichier.size > TAILLE_MAX:
        raise trop
    with illisible():
        fichier.seek(max(0, fichier.size - 42))
        fin = fichier.read()
        # Fin d'un zip ordinaire, sans commentaire ni ZIP64 : les seuls que l'export produise.
        if len(fin) < 42 or fin[-22:-18] != b"PK\5\6" or fin[-2:] != b"\0\0" or fin[:4] == b"PK\6\7":
            raise ValueError
        nombre, table = struct.unpack("<HL", fin[-12:-6])
        if nombre > NOMBRE_MAX or table > NOMBRE_MAX * 200:
            raise trop
        fichier.seek(0)
        archive = zipfile.ZipFile(fichier)
        if len(archive.infolist()) > NOMBRE_MAX or sum(i.file_size for i in archive.infolist()) > TAILLE_MAX:
            raise trop
        if any(i.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for i in archive.infolist()):
            raise ValueError
    return archive


def lire(archive):
    """Contenu de `export.json`, une fois vérifiés sa forme, ses renvois et la présence des PDF."""
    maximum = Instance.objects.get().taille_pdf
    with illisible():
        with archive.open("export.json") as f:
            texte = f.read(MANIFESTE_MAX + 1)  # jamais `read()` : la taille annoncée peut mentir
        if len(texte) > MANIFESTE_MAX:
            raise ValueError
        m = json.loads(texte)
        if not isinstance(m, dict) or m.get("format") != FORMAT:
            raise ValueError
        for c in m["chants"] if isinstance(m.get("chants"), list) else []:
            if isinstance(c, dict):  # « messe » manque aux exports d'avant ce champ
                c.setdefault("messe", "")
                for p in c["partitions"] if isinstance(c.get("partitions"), list) else []:
                    if isinstance(p, dict):
                        p.setdefault("defaut", False)
        for r in m["recueils"] if isinstance(m.get("recueils"), list) else []:
            if isinstance(r, dict):  # de même « categorie », « annexe_de » et « couverture »
                r.setdefault("categorie", "")
                r.setdefault("annexe_de", None)
                r.setdefault("couverture", None)
        if m.get("version") != VERSION:
            raise ValidationError(_("Cet export vient d'une version plus récente de l'application : mettez d'abord celle-ci à jour."))
        if not conforme(m, SCHEMA) or len(m["chants"]) > NOMBRE_MAX:
            raise ValueError
        moments, temps, recueils = ({f["id"] for f in m[liste]} for liste in ("moments", "temps", "recueils"))
        if not ({x["reprend"] for x in m["moments"]} <= moments | {None} and {x["annexe_de"] for x in m["recueils"]} <= recueils | {None}):
            raise ValueError
        fichiers = [r["fichier"] for r in m["recueils"] if r["fichier"]]
        for c in m["chants"]:
            if not (set(c["moments"]) <= moments and set(c["temps"]) <= temps and {r["recueil"] for r in c["references"]} <= recueils):
                raise ValueError
            for p in c["partitions"]:
                if p["fichier"]:
                    fichiers.append(p["fichier"])
                elif p["reference"] is None or not 0 <= p["reference"] < len(c["references"]):
                    raise ValueError
        couvertures = [r["couverture"] for r in m["recueils"] if r["couverture"]]
        if len(set(fichiers + couvertures)) < len(fichiers + couvertures):  # un seul PDF cité mille fois remplirait le disque
            raise ValueError
        if any(archive.getinfo(nom).file_size > COUVERTURE_MAX for nom in couvertures):  # son contenu : vérifié à l'ajout
            raise ValueError
        for nom in fichiers:
            if archive.getinfo(nom).file_size > maximum * 1024 * 1024:
                texte = _("Ce fichier contient un PDF de plus de %d Mo. L'administrateur peut relever cette limite : Réglages, Répertoire.")
                raise ValidationError(texte % maximum)
            with archive.open(nom) as f:
                if not f.read(1024).lstrip().startswith(b"%PDF-"):
                    raise ValueError
    return m


def _empreinte_recueil(r):
    # Les champs ajoutés ensuite, seulement si remplis : les empreintes des imports d'avant restent les mêmes.
    suite = [r.categorie] if r.categorie else []
    return [r.nom, r.sigle, r.fichier.name] + suite + [[n, v] for n, v in (("annexe_de", r.annexe_de_id), ("image", r.image.name)) if v]


def cle(valeurs):
    return tuple(" ".join(simple(v).split()) for v in valeurs)


def compatibles(a, b):
    """Une valeur vide ne contredit rien."""
    return not a or not b or a == b


def analyser(m):
    """Ce que l'import ajouterait, et ce qu'il reconnaît ici. Un chant déjà présent est laissé tel quel, avec tout ce qui en dépend.

    Déjà présent : même titre, mêmes crédits et même cote ; ou même titre et même numéro d'un recueil, sans crédit contraire.
    Dans les deux cas, pas deux messes renseignées et différentes."""
    ici, numeros = {}, {}
    for messe, *v in Chant.objects.values_list("messe", *IDENTITE):
        ici.setdefault(cle(v), []).append(cle([messe])[0])
    titres = {c[0] for c in ici}
    for sigle, numero, messe, *v in Reference.objects.values_list("recueil__sigle", "numero", "chant__messe", *(f"chant__{champ}" for champ in IDENTITE)):
        numeros.setdefault((sigle, numero, cle(v)[0]), []).append((cle(v), cle([messe])[0]))
    recueils = {r["id"]: r for r in m["recueils"]}
    nouveaux, presents = [], []
    for c in m["chants"]:
        k = cle(c[champ] for champ in IDENTITE)
        memes = [autre for r in c["references"] for autre in numeros.get((recueils[r["recueil"]]["sigle"], r["numero"], k[0]), [])]
        messe = cle([c["messe"]])[0]
        memes_messes = [x for autre, x in memes if all(map(compatibles, k, autre))] + ici.get(k, [])
        if any(compatibles(messe, x) for x in memes_messes):
            presents.append(c)
        else:
            nouveaux.append(c | {"homonyme": k[0] in titres})

    moments, moments_ici = {x["id"]: x for x in m["moments"]}, {simple(x.nom): x for x in Moment.objects.all()}
    voulus = {i for c in nouveaux for i in c["moments"]}
    voulus |= {moments[i]["reprend"] for i in voulus if simple(moments[i]["nom"]) not in moments_ici} - {None}
    temps, saisons = {}, {}
    for t in Temps.objects.all():
        temps[simple(t.nom)] = t
        if t.saison:
            saisons.setdefault(t.saison, t)  # le même temps, nommé dans une autre langue
    temps_voulus = {i for c in nouveaux for i in c["temps"]}
    sigles = {r.sigle: r for r in Recueil.objects.all()}
    recueils_voulus = {r["recueil"] for c in nouveaux for r in c["references"]}
    recueils_voulus |= {recueils[i]["annexe_de"] for i in recueils_voulus if recueils[i]["sigle"] not in sigles} - {None}
    fonctions = {simple(f.nom): f for f in Fonction.objects.all()}
    # Par catégorie : [(fiche du zip, objet d'ici ou None)]
    return {
        "nouveaux": nouveaux,
        "presents": presents,
        "moments": [(x, moments_ici.get(simple(x["nom"]))) for i, x in moments.items() if i in voulus],
        "temps": [(x, temps.get(simple(x["nom"])) or saisons.get(x["saison"])) for x in m["temps"] if x["id"] in temps_voulus],
        "recueils": [(x, sigles.get(x["sigle"])) for i, x in recueils.items() if i in recueils_voulus],
        "fonctions": fonctions,
        "inconnues": sorted({n for c in nouveaux for p in c["partitions"] for n in p["fonctions"] if simple(n) not in fonctions}),
    }


@contextmanager
def sans_journal():
    """Une seule ligne au journal pour tout l'import, inscrite par la vue, au lieu d'une par chant."""
    jeton = demandeur.set(None)
    try:
        yield
    finally:
        demandeur.reset(jeton)


def ajouter(pk):
    """Ajoute le contenu de cet `Import` ; tout ou rien, fichiers compris. None s'il est déjà fait.

    À appeler hors d'une transaction : les fichiers écrits ne sont effacés qu'une fois la base revenue en arrière."""
    ecrits = []
    try:
        with sans_journal(), transaction.atomic():
            objet = Import.objects.select_for_update().filter(pk=pk, fait_le=None).first()  # double clic
            if not objet:
                return None
            with objet.fichier.open() as fichier, ouvrir(fichier) as archive:
                objet.contenu = _ajouter(archive, lire(archive), ecrits)
            retirer(objet.fichier.storage, objet.fichier.name)
            objet.fichier, objet.fait_le = "", timezone.now()
            objet.save()
            return objet
    except BaseException:
        for nom in ecrits:
            default_storage.delete(nom)
        raise


def situer(erreur, nom):
    return ValidationError(_("« %(nom)s » : %(erreur)s") % {"nom": nom, "erreur": " ".join(erreur.messages)})


def enregistrer(objet, nom):
    try:
        objet.full_clean()
    except ValidationError as e:
        raise situer(e, nom)
    objet.save()


def identiques(a, b):
    return a.size == b.size and all(x == y for x, y in zip(a.chunks(), b.chunks()))


def _ajouter(archive, m, ecrits):
    from .forms import ChampCouverture  # `forms` importe ce module

    plan, place = analyser(m), TAILLE_MAX

    def extraire(nom, titre):
        """Copie sur le disque, sans nom : `titre` ne sert qu'aux messages d'erreur."""
        copie = File(TemporaryFile(), titre)
        with illisible(), archive.open(nom) as source:
            copyfileobj(source, copie)
        copie.seek(0)
        return copie

    def deposer(modele, contenu):
        nonlocal place
        place -= contenu.size
        if place < 0:  # des extraits d'un même recueil, répétés sans fin
            raise ValidationError(_("Le contenu de ce fichier est trop gros."))
        nom = chemin(modele, "")
        ecrits.append(nom)  # avant l'écriture : disque plein, il en resterait un morceau
        return default_storage.save(nom, contenu)

    def illustrer(contenu):
        """Réencodée comme une image envoyée : ce qui n'en est pas une est refusé."""
        nonlocal place
        image = ChampCouverture(required=False).reduire(contenu)
        place -= image.size
        if place < 0:
            raise ValidationError(_("Le contenu de ce fichier est trop gros."))
        nom = chemin_couverture(None, "")
        ecrits.append(nom)
        return default_storage.save(nom, image)

    def decouper(feuilles, r, chant, titre):
        """Les pages d'un recueil dont le PDF ne vient pas ici, en partition à part."""
        debut = r["premiere"] or 0
        fin = r["derniere"] or debut
        if not feuilles or not 1 <= debut <= fin <= len(feuilles):
            raise ValidationError(_("« %s » : une partition n'a pas de PDF.") % titre)
        with TemporaryFile() as extrait:
            try:
                assembler((sans_liens(f) for f in feuilles[debut - 1 : fin]), extrait)
            except Exception:  # pypdf laisse passer des erreurs de toutes sortes
                raise ValidationError(_("« %s » n'est pas un PDF lisible.") % titre)
            return Partition(chant=chant, pages=fin - debut + 1, fichier=deposer(Partition, File(extrait)))

    moments, moments_crees = {}, []
    for fiche, ici in plan["moments"]:
        if not ici:
            enregistrer(ici := Moment(nom=fiche["nom"]), fiche["nom"])
            moments_crees.append((ici, fiche["reprend"]))
            for nom in fiche["etiquettes"]:
                if not (etiquette := Etiquette.objects.filter(nom__iexact=nom).first()):
                    enregistrer(etiquette := Etiquette(nom=nom), nom)
                ici.etiquettes.add(etiquette)
        moments[fiche["id"]] = ici
    for moment, reprend in moments_crees:
        vise = moments.get(reprend)
        # Mêmes conditions que `MomentForm.clean_partage`.
        if vise and vise != moment and not vise.partage_id and not Moment.objects.filter(partage=moment).exists():
            moment.partage = vise
            moment.save()
    temps, temps_crees = {}, []
    for fiche, ici in plan["temps"]:
        if not ici:
            enregistrer(ici := Temps(nom=fiche["nom"], saison=fiche["saison"]), fiche["nom"])
            temps_crees.append(ici)
        temps[fiche["id"]] = ici

    recueils, recueils_crees, annexes, chants = {}, [], [], []
    with ExitStack() as copies:
        for fiche, ici in plan["recueils"]:
            pdf = copies.enter_context(extraire(fiche["fichier"], fiche["nom"])) if fiche["fichier"] else None
            pages, feuilles = controler(pdf) if pdf else 0, None
            if not ici:
                ici = Recueil(nom=fiche["nom"], sigle=fiche["sigle"], categorie=fiche["categorie"], pages=pages)
                if pdf:
                    ici.fichier = deposer(Recueil, pdf)
                if fiche["couverture"]:
                    with extraire(fiche["couverture"], fiche["nom"]) as image:
                        ici.image = illustrer(image)
                enregistrer(ici, fiche["nom"])
                recueils_crees.append(ici)
                annexes.append((ici, fiche["annexe_de"]))
            elif pdf and not (ici.fichier and default_storage.exists(ici.fichier.name) and identiques(pdf, ici.fichier)):
                # Son PDF d'ici est absent ou différent : les numéros de page n'y vaudraient rien, chaque chant prend un extrait.
                pdf.seek(0)
                feuilles = PdfReader(pdf).pages
            recueils[fiche["id"]] = ici, bool(pdf) and feuilles is None, feuilles
        for r, maitre in annexes:
            vise = recueils[maitre][0] if maitre in recueils else None
            # Mêmes conditions que `Recueil.clean`.
            if vise and vise != r and not vise.annexe_de_id and not r.annexes.exists():
                r.annexe_de = vise
                r.save()

        for c in plan["nouveaux"]:
            chant = Chant(**{champ: c[champ] for champ in (*CHAMPS, "messe", "paroles_relevees", "archive")})
            enregistrer(chant, c["titre"])
            chants.append(chant.pk)
            chant.moments.set([moments[i] for i in c["moments"]])
            chant.temps.set([temps[i] for i in c["temps"]])
            references = []
            for r in c["references"]:
                recueil, memes_pages, _feuilles = recueils[r["recueil"]]
                reference = Reference(recueil=recueil, chant=chant, nature=r["nature"], numero=r["numero"])
                if memes_pages:
                    reference.premiere, reference.derniere = r["premiere"], r["derniere"]
                enregistrer(reference, c["titre"])  # avec des pages, elle crée sa partition
                references.append(reference)
            for p in c["partitions"]:
                libelle = p["libelle"] or ", ".join(n for n in p["fonctions"] if simple(n) not in plan["fonctions"])[:100]
                if p["fichier"]:
                    with extraire(p["fichier"], c["titre"]) as pdf:
                        partition = Partition(chant=chant, pages=controler(pdf), fichier=deposer(Partition, pdf))
                elif (reference := references[p["reference"]]).premiere:
                    partition = Partition.objects.get(reference=reference)
                else:
                    r = c["references"][p["reference"]]
                    partition = decouper(recueils[r["recueil"]][2], r, chant, c["titre"])
                    libelle = libelle or str(reference)[:100]
                partition.libelle, partition.note, partition.par_defaut = libelle, p["note"], p["defaut"]
                try:
                    partition.clean_fields(exclude=["fichier", "reference", "proprietaire"])
                except ValidationError as e:
                    raise situer(e, c["titre"])
                partition.save()
                partition.fonctions.set([f for n in p["fonctions"] if (f := plan["fonctions"].get(simple(n)))])
    return {
        "chants": empreintes(chants),
        "recueils": {r.pk: _empreinte_recueil(r) for r in recueils_crees},
        "moments": {x.pk: x.nom for x, _reprend in moments_crees},
        "temps": {x.pk: x.nom for x in temps_crees},
    }


def empreintes(pks):
    """{chant: empreinte de sa fiche, de ses références et de ses partitions}. Des paroles relevées par l'application n'y comptent pas."""
    resultat = {}
    for c in Chant.objects.filter(pk__in=pks).prefetch_related("moments", "temps", "reference_set", "partition_set__fonctions"):
        etat = [
            # « messe » seulement si remplie : les empreintes des imports d'avant ce champ restent les mêmes.
            [getattr(c, champ) for champ in (*IDENTITE, "langue", "note", "archive")] + ([c.messe] if c.messe else []),
            "" if c.paroles_relevees else c.paroles,
            sorted(x.pk for x in c.moments.all()),
            sorted(x.pk for x in c.temps.all()),
            sorted([r.pk, r.recueil_id, r.nature, r.numero, r.premiere, r.derniere] for r in c.reference_set.all()),
            sorted([p.pk, p.fichier.name, p.libelle, p.note, p.etat, p.proprietaire_id, sorted(f.pk for f in p.fonctions.all()), *["defaut"] * p.par_defaut] for p in c.partition_set.all()),
        ]
        resultat[c.pk] = hashlib.sha256(json.dumps(etat).encode()).hexdigest()
    return resultat


def trier(objet):
    """(chants à supprimer avec cet import, chants à garder : dans un programme ou un recueil personnalisé, ou modifiés depuis)."""
    avant = {int(pk): e for pk, e in objet.contenu.get("chants", {}).items()}
    apres = empreintes(list(avant))
    utilises = {pk for m in (Ligne, ChantRecueil) for pk in m.objects.filter(chant__in=list(avant)).values_list("chant", flat=True)}
    intacts = {pk for pk, e in apres.items() if e == avant[pk] and pk not in utilises}
    return Chant.objects.filter(pk__in=intacts), Chant.objects.filter(pk__in=apres.keys() - intacts)


def defaire(objet):
    """Supprime l'import et ce qu'il a ajouté, sauf ce qui sert ou a changé depuis. Renvoie les chants gardés."""
    chants, recueils, moments, temps = (
        {int(pk): e for pk, e in objet.contenu.get(liste, {}).items()} for liste in ("chants", "recueils", "moments", "temps")
    )
    with sans_journal(), transaction.atomic():
        # Verrou : personne ne met un de ces chants dans un programme entre le tri et la suppression.
        list(Chant.objects.select_for_update().filter(pk__in=list(chants)))
        intacts, gardes = trier(objet)
        intacts.delete()
        # Les annexes d'abord : leur recueil principal reste s'il en garde une.
        for r in Recueil.objects.filter(pk__in=list(recueils), reference=None).order_by(F("annexe_de").asc(nulls_last=True)):
            if _empreinte_recueil(r) == recueils[r.pk] and not r.annexes.exists():
                r.delete()
        # Ceux qui en reprennent un autre d'abord : l'autre est alors libre.
        for x in Moment.objects.filter(pk__in=list(moments)).order_by(F("partage").asc(nulls_last=True)):
            Moment.objects.filter(pk=x.pk, nom=moments[x.pk], chant=None, ligne=None, lignetype=None, moment=None).delete()
        for pk, nom in temps.items():
            Temps.objects.filter(pk=pk, nom=nom, chant=None).delete()
        Etiquette.objects.filter(moment=None).delete()  # une étiquette sans moment ne sert plus
        objet.delete()
        return list(gardes)
