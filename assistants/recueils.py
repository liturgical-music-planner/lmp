"""Recueils et leur sommaire : lire les pages du PDF, y poser les chants par lots, relire, corriger."""

import logging
import subprocess
import tempfile
from pathlib import Path
from threading import Lock

from django.core.paginator import Paginator
from django.db.models import Count
from pypdf import PdfReader

from planning.noms import noms_liturgiques
from repertoire import paroles
from repertoire.forms import RecueilForm, ReferenceForm, saison_de
from repertoire.models import Chant, Partition, Recueil, Reference, Temps, indispensables, relayer
from repertoire.pdf import assembler, sans_liens

from .chants import BREF, GERER, ID, NOUVEAU, creer, erreurs
from .outils import ErreurOutil, objet, outil

VOIR = "repertoire.voir_partitions"
PAGES_MAX = 4  # par appel : une page scannée demande plusieurs secondes
LIGNES_MAX = 30  # par appel : chaque ligne avec des pages fait aussi relever les paroles
POIDS_MAX = 600_000  # octets d'images par réponse : au-delà d'un Mo une fois encodée, des assistants la refusent
TEXTE_MAX = 10_000  # caractères par page
OCR = Lock()  # une seule page à la fois ; pas `paroles.FILE`, que les lignes déjà posées occupent longtemps

PLACE = {
    "nature": {"type": "string", "enum": Reference.Nature.values, "description": "Ce que contient « numero » : un nombre, une référence libre (« 10 bis ») ou le nom d'une célébration."},
    "numero": {"type": "string", "description": "« 123 », « A 12-3 » ou « 3e dimanche du temps ordinaire, année B », selon « nature »."},
    "premiere": {"type": "integer", "minimum": 0, "maximum": 32767, "description": "Première page, comptée dans le PDF et non celle imprimée. 0 : aucune page."},
    "derniere": {"type": "integer", "minimum": 1, "maximum": 32767, "description": "Dernière page. Absente alors que « premiere » est donnée : une seule page."},
}
MALGRE = {"type": "boolean", "description": "Vrai : continuer même si des programmes à venir y perdent leur partition."}


def _decrire(r):
    return {"id": r.pk, "nature": r.nature, "numero": r.numero, "chant": r.chant_id, "titre": str(r.chant), "premiere": r.premiere, "derniere": r.derniere}


@outil("Lister les recueils", "Recueils du répertoire : sigle, catégorie, recueil dont il est l'annexe, nombre de pages du PDF (0 : pas de PDF) et de lignes au sommaire.", droit=VOIR)
def lister_recueils(compte):
    liste = Recueil.objects.annotate(nombre=Count("reference"))
    return {"recueils": [{"id": r.pk, "nom": r.nom, "sigle": r.sigle, "categorie": r.categorie, "annexe_de": r.annexe_de_id, "pages": r.pages, "lignes": r.nombre} for r in liste]}


@outil(
    "Voir le sommaire d'un recueil",
    "Lignes du sommaire, dans l'ordre, avec leur chant et leurs pages dans le PDF. 200 lignes par page de résultat.",
    droit=VOIR, parametres={"recueil": ID, "page": {"type": "integer", "minimum": 1, "description": "1 si absent."}}, requis=["recueil"],
)
def voir_sommaire(compte, recueil, page=1):
    r = Recueil.objects.get(pk=recueil)
    pages = Paginator(r.sommaire(), 200)
    lignes = pages.page(page).object_list if page <= pages.num_pages else []
    return {
        "recueil": r.nom, "sigle": r.sigle, "pages_du_pdf": r.pages, "total": pages.count, "page": page, "pages": pages.num_pages,
        "lignes": [_decrire(ligne) for ligne in lignes],
    }


def _texte(chemin, n):
    """(texte de la page, vrai s'il vient de l'OCR), à peu près dans sa mise en page."""
    texte = paroles.lancer("pdftotext", "-layout", "-f", str(n), "-l", str(n), str(chemin), "-").strip()
    if len(paroles.MOT.findall(texte)) >= paroles.MOTS_MIN or not paroles.ocr_possible():
        return texte[:TEXTE_MAX], False
    try:
        with OCR:
            installees = paroles.lancer("tesseract", "--list-langs").split()
            _l, _h, mots = paroles.reconnaitre(chemin, n, "+".join(l for l in paroles.LANGUES_OCR if l in installees), 30)
    except subprocess.SubprocessError:
        logging.getLogger(__name__).info("OCR abandonné, page %d", n, exc_info=True)
        return texte[:TEXTE_MAX], False
    return "\n".join(" ".join(m.t for m in rangee) for rangee in paroles.rangees(mots))[:TEXTE_MAX], True


def _image(chemin, n):
    sortie = chemin.with_name(f"image{n}")
    for taille in (1400, 1000, 700):  # un scan bruité se compresse mal
        paroles.lancer("pdftoppm", "-f", str(n), "-l", str(n), "-scale-to", str(taille), "-gray", "-png", "-singlefile", str(chemin), str(sortie))
        octets = Path(f"{sortie}.png").read_bytes()
        if len(octets) <= POIDS_MAX:
            break
    return octets


@outil(
    "Lire les pages d'un recueil",
    f"Texte et image de {PAGES_MAX} pages au plus du PDF d'un recueil (texte reconnu si la page est scannée : « ocr », à vérifier sur l'image). "
    "« suite » : page par où continuer. Les pages se comptent dans le PDF : comparer avec les numéros imprimés pour trouver le décalage.",
    droit=VOIR,
    parametres={
        "recueil": ID,
        "premiere": {"type": "integer", "minimum": 1, "description": "Première page à lire."},
        "nombre": {"type": "integer", "minimum": 1, "maximum": PAGES_MAX, "description": f"{PAGES_MAX} si absent."},
        "images": {"type": "boolean", "description": "Faux : le texte seul. Vrai si absent."},
    },
    requis=["recueil", "premiere"],
)
def lire_pages_recueil(compte, recueil, premiere, nombre=PAGES_MAX, images=True):
    r = Recueil.objects.get(pk=recueil)
    if not r.fichier:
        raise ErreurOutil("Ce recueil n'a pas de PDF : il s'ajoute dans l'application, page du recueil, « Modifier ».")
    if premiere > r.pages:
        raise ErreurOutil(f"Cette page n'existe pas : le PDF en compte {r.pages}.")
    lues, vues = [], []
    with tempfile.TemporaryDirectory() as dossier:
        chemin = Path(dossier, "p.pdf")
        with r.fichier.open() as contenu, chemin.open("w+b") as extrait:
            assembler([sans_liens(p) for p in PdfReader(contenu).pages[premiere - 1 : premiere - 1 + nombre]], extrait)
        for n in range(1, min(nombre, r.pages - premiere + 1) + 1):
            if images:
                image = _image(chemin, n)
                if vues and sum(map(len, vues)) + len(image) > POIDS_MAX:
                    break
                vues.append(image)
            texte, ocr = _texte(chemin, n)
            lues.append({"page": premiere + n - 1, "texte": texte, "ocr": ocr})
    suite = premiere + len(lues)
    return {"pages_du_pdf": r.pages, "pages": lues, "suite": suite if suite <= r.pages else None}, vues


def _enregistrer(recueil, champs):
    tout = {"nom": recueil.nom, "sigle": recueil.sigle, "categorie": recueil.categorie, "annexe_de": recueil.annexe_de_id} | champs
    form = RecueilForm(tout | {"annexe_de": tout["annexe_de"] or ""}, instance=recueil)
    if not form.is_valid():
        raise erreurs(form)
    r = form.save()
    return {"id": r.pk, "nom": r.nom, "sigle": r.sigle, "categorie": r.categorie, "annexe_de": r.annexe_de_id, "pages": r.pages}


NOM = {
    "nom": {"type": "string"},
    "sigle": {"type": "string", "maxLength": 20, "description": "Court et unique : il précède le numéro, « ABC 123 »."},
    "categorie": {"type": "string", "maxLength": 200, "description": "Facultative, pour grouper les recueils : reprendre de préférence une catégorie existante (lister_recueils)."},
    "annexe_de": {"type": "integer", "minimum": 0, "description": "Identifiant du recueil principal dont celui-ci est l'annexe ; 0 : recueil ordinaire. Une annexe n'a pas d'annexe."},
}


@outil(
    "Créer un recueil", "Ajoute un recueil, sans PDF : celui-ci s'ajoute dans l'application, page du recueil, « Modifier ».",
    droit=GERER, ecrit=True, parametres=NOM, requis=["nom", "sigle"],
)
def creer_recueil(compte, **champs):
    return _enregistrer(Recueil(), champs)


@outil("Modifier un recueil", "Change le nom, le sigle, la catégorie d'un recueil, ou le recueil dont il est l'annexe.", droit=GERER, ecrit=True, parametres={"id": ID} | NOM, requis=["id"])
def modifier_recueil(compte, id, **champs):
    return _enregistrer(Recueil.objects.get(pk=id), champs)


def _liberer(partitions, malgre):
    """Mêmes garde-fous que `repertoire.views.retirer_partitions`, avant de supprimer ce dont elles viennent."""
    from repertoire.views import usage_a_venir  # au démarrage, les vues ne sont pas encore chargeables

    if seuls := indispensables(partitions):
        noms = ", ".join(f"« {c} »" for c in seuls[:10])
        raise ErreurOutil(f"Déjà utilisée pour un office passé, et sans autre partition : {noms}. Ajouter d'abord une autre partition.")
    if not malgre and (texte := usage_a_venir(partitions)):
        raise ErreurOutil(f"{texte} Pour continuer : « malgre_programmes ».")
    relayer(partitions)


@outil(
    "Supprimer un recueil", "Supprime définitivement un recueil, son PDF et son sommaire. Les chants restent, sans les pages de ce recueil.",
    droit=GERER, ecrit=True, parametres={"id": ID, "malgre_programmes": MALGRE}, requis=["id"],
)
def supprimer_recueil(compte, id, malgre_programmes=False):
    r = Recueil.objects.get(pk=id)
    _liberer(Partition.objects.filter(reference__recueil=r), malgre_programmes)
    r.delete()
    return {"supprime": id}


def _placer(r, place):
    """Remplit et enregistre une ligne du sommaire ; ce que `place` ne dit pas reste."""
    if place.get("premiere") and not r.recueil.fichier:
        raise ErreurOutil("ce recueil n'a pas de PDF, ne pas donner de pages.")
    avant = {"nature": r.nature, "numero": r.numero, "premiere": r.premiere, "derniere": None if "premiere" in place else r.derniere}
    tout = avant | place
    if tout["derniere"] and not tout["premiere"]:
        raise ErreurOutil("« derniere » sans « premiere ».")
    donnees = {"nature": tout["nature"], tout["nature"]: tout["numero"], "premiere": tout["premiere"] or "", "derniere": tout["derniere"] or ""}
    form = ReferenceForm(donnees, instance=r)
    if not form.is_valid():
        raise erreurs(form)
    return form.save()


def _poser(recueil, ligne, rang, crees):
    fiche = {champ: ligne[champ] for champ in BREF if champ in ligne}
    place = {champ: ligne[champ] for champ in PLACE if champ in ligne}
    if ("chant" in ligne) == bool(fiche):
        raise ErreurOutil("donner soit « chant » (existant), soit la fiche du chant à créer (« titre »…).")
    if fiche:
        chant = creer(fiche, ligne.get("nouveau", False), crees)
        crees[chant.pk] = rang
    elif not (chant := Chant.objects.filter(pk=ligne["chant"]).first()):
        raise ErreurOutil(f"chant {ligne['chant']} introuvable.")
    r = _placer(Reference(recueil=recueil, chant=chant), place)
    if fiche and "temps" not in fiche and r.nature == Reference.Nature.CELEBRATION:  # déduit, comme dans la page du recueil
        chant.temps.set(Temps.objects.filter(saison=saison_de(r.numero, noms_liturgiques())))
    return r


def _par_lot(lignes, fonction):
    """Tout ou rien, mais toutes les erreurs d'un coup."""
    faites, refus = [], []
    for rang, ligne in enumerate(lignes, 1):
        try:
            faites.append(fonction(rang, ligne))
        except ErreurOutil as erreur:
            refus.append(f"Ligne {rang} : {erreur}")
    if refus:
        raise ErreurOutil("Rien n'a été enregistré. " + "\n".join(refus))
    return {"lignes": [_decrire(r) for r in faites]}


@outil(
    "Compléter le sommaire d'un recueil",
    f"Ajoute {LIGNES_MAX} lignes au plus au sommaire. Chacune place un chant : « chant », identifiant d'un chant existant, ou sa fiche (« titre »…) pour le créer. "
    "Un titre proche d'un chant existant est refusé avec les identifiants à reprendre, sauf avec « nouveau ». Une erreur annule tout le lot.",
    droit=GERER, ecrit=True,
    parametres={
        "recueil": ID,
        "lignes": {"type": "array", "maxItems": LIGNES_MAX, "items": objet(PLACE | {"chant": ID} | BREF | {"nouveau": NOUVEAU}, ["numero"])},
    },
    requis=["recueil", "lignes"],
)
def completer_sommaire(compte, recueil, lignes):
    r, crees = Recueil.objects.get(pk=recueil), {}
    return _par_lot(lignes, lambda rang, ligne: _poser(r, ligne, rang, crees))


@outil(
    "Corriger le sommaire d'un recueil",
    f"Change les seuls champs donnés de {LIGNES_MAX} lignes au plus, par leur « id » (voir_sommaire). Une erreur annule tout le lot. "
    "Pour changer le chant d'une ligne : retirer_du_sommaire, puis completer_sommaire.",
    droit=GERER, ecrit=True,
    parametres={"lignes": {"type": "array", "maxItems": LIGNES_MAX, "items": objet({"id": ID} | PLACE, ["id"])}}, requis=["lignes"],
)
def corriger_sommaire(compte, lignes):
    def corriger(_rang, ligne):
        r = Reference.objects.select_related("recueil", "chant").filter(pk=ligne["id"]).first()
        if not r:
            raise ErreurOutil(f"id {ligne['id']} introuvable.")
        return _placer(r, {champ: ligne[champ] for champ in PLACE if champ in ligne})

    return _par_lot(lignes, corriger)


@outil(
    "Retirer des lignes d'un sommaire", "Supprime ces lignes du sommaire, par leur « id » (voir_sommaire), et leurs pages. Les chants restent.",
    droit=GERER, ecrit=True, parametres={"ids": {"type": "array", "items": ID}, "malgre_programmes": MALGRE}, requis=["ids"],
)
def retirer_du_sommaire(compte, ids, malgre_programmes=False):
    lignes = Reference.objects.filter(pk__in=ids)
    if inconnus := set(ids) - {r.pk for r in lignes}:
        raise ErreurOutil(f"Introuvables : {', '.join(map(str, sorted(inconnus)))}. Rien n'a été retiré.")
    _liberer(Partition.objects.filter(reference__in=ids), malgre_programmes)
    lignes.delete()
    return {"retirees": sorted(set(ids))}
