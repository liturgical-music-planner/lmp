"""Lecture, contrôle et assemblage des PDF."""

import logging
import os
import subprocess
import threading
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, NameObject

from socle.models import Instance

from .paroles import lancer

DESSINS = threading.BoundedSemaphore(2)  # une page de couvertures ne lance pas un pdftoppm par fil du serveur


def controler(fichier):
    """Nombre de pages d'un PDF envoyé ; refuse (ValidationError) ce qu'on ne saurait pas assembler ensuite."""
    maximum = Instance.objects.get().taille_pdf
    if fichier.size > maximum * 1024 * 1024:
        texte = _("« %(nom)s » dépasse %(max)d Mo. L'administrateur peut relever cette limite : Réglages, Répertoire.")
        raise ValidationError(texte % {"nom": fichier.name, "max": maximum})
    protege = False
    try:
        # Le contenu fait foi, pas le nom ni le type annoncés.
        if not fichier.read(1024).lstrip().startswith(b"%PDF-"):
            raise ValueError
        lecteur = PdfReader(fichier)
        protege = lecteur.is_encrypted
        pages = len(lecteur.pages)
        with TemporaryFile() as essai:  # sur le disque : un recueil scanné peut peser des centaines de Mo
            assembler(lecteur.pages, essai)  # une page abîmée au milieu ne se voit qu'ainsi
    except Exception:  # pypdf laisse passer des erreurs de toutes sortes sur un fichier abîmé
        if protege:
            raise ValidationError(_("« %s » est protégé : enregistrez-en une copie sans mot de passe.") % fichier.name)
        raise ValidationError(_("« %s » n'est pas un PDF lisible.") % fichier.name)
    finally:
        fichier.seek(0)
    if protege:
        raise ValidationError(_("« %s » est protégé : enregistrez-en une copie sans mot de passe.") % fichier.name)
    return pages


def pages(partition):
    """Pages d'une partition, une à une : tout son fichier, ou un extrait du recueil. À copier au passage : le fichier se referme à la fin."""
    r = partition.reference
    with (r.recueil if r else partition).fichier.open() as contenu:
        toutes = PdfReader(contenu).pages
        yield from (sans_liens(p) for p in toutes[r.premiere - 1 : r.derniere]) if r else toutes


def feuille(pdf, n):
    """La page `n` seule, en PDF."""
    with pdf.open() as contenu:
        return assembler([sans_liens(PdfReader(contenu).pages[n - 1])])


def vignette(nom):
    """Nom de l'image de la première page de ce PDF ; "" sans PDF. Un PDF remplacé change de nom, donc d'image."""
    return f"couvertures/{Path(nom).stem}.jpg" if nom else ""


def couverture(fichier):
    """`vignette` de ce PDF, dessinée à la première demande ; "" s'il n'y a pas de PDF ou s'il ne se dessine pas."""
    nom = vignette(fichier.name)
    if not nom or (cible := Path(fichier.storage.path(nom))).exists():
        return nom
    if cache.get(f"sans-{nom}"):  # un PDF qui échoue n'est pas repris à chaque affichage de la liste
        return ""
    try:
        with TemporaryDirectory() as dossier:
            image = Path(dossier, "p")
            # -scale-to : l'image reste bornée quelle que soit la taille annoncée de la page.
            with DESSINS:
                lancer("pdftoppm", "-f", "1", "-l", "1", "-scale-to", "600", "-jpeg", "-singlefile", fichier.path, str(image), delai=15)
            octets = image.with_suffix(".jpg").read_bytes()
        cible.parent.mkdir(parents=True, exist_ok=True)
        provisoire = cible.with_name(f"{cible.name}.{os.getpid()}-{threading.get_ident()}")
        provisoire.write_bytes(octets)
        os.replace(provisoire, cible)  # jamais d'image à moitié écrite, que le navigateur garderait
    except (OSError, subprocess.SubprocessError):
        logging.getLogger(__name__).info("Couverture illisible", exc_info=True)
        cache.set(f"sans-{nom}", True, 3600)
        return ""
    return nom


def sans_liens(page):
    """Copier un lien interne emporterait la page visée, et de proche en proche tout le recueil.

    Limite : des images partagées par toutes les pages suivraient encore ; à trier si un recueil est fait ainsi.
    """
    page.pop("/B", None)  # fil de lecture, d'une page à l'autre
    if "/Annots" in page:  # les notes manuscrites restent
        mene = lambda a: a.get("/Subtype") in ("/Link", "/Widget") or {"/A", "/AA", "/Dest"} & a.keys()  # noqa: E731
        gardees = [a for a in page["/Annots"].get_object() if not mene(a.get_object())]
        page[NameObject("/Annots")] = ArrayObject(gardees)
    return page


def assembler(feuilles, contenu=None):
    ecrit, contenu = PdfWriter(), contenu or BytesIO()
    for feuille in feuilles:
        ecrit.add_page(feuille)
    ecrit.write(contenu)
    contenu.seek(0)
    return contenu
