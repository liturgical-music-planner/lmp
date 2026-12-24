"""Feuille de chants d'un office : titres, références et notes, jamais le texte des chants."""

from io import BytesIO

from django.utils.formats import date_format
from django.utils.timezone import localtime
from pypdf import PageObject, PdfWriter, Transformation

from socle.feuille import GRIS
from socle.models import Instance

from .livret import feuille, lignes_du_programme, references, sur_une_page


def contenu(acces, format):
    return sur_une_page(lambda e: dessiner(acces, format, e))


def dessiner(acces, format, e):
    instance, office = Instance.objects.get(), acces.office
    pdf = feuille(str(office), format, 12 if format == "A5" else 18, e)
    pdf.logo(instance)
    pdf.ecrire(str(office), 18, "B")
    pdf.ecrire(date_format(localtime(office.debut), "l j F Y, H:i").capitalize(), 11, gris=GRIS)
    pdf.ln(4)
    for x in lignes_du_programme(acces):
        if not (x.chant or x.texte):  # partition reprise d'un autre moment : rien à chanter de plus ici
            continue
        pdf.ecrire(x.nom_moment, 9, gris=GRIS)
        pdf.ecrire(str(x.chant or x.texte), 12, "B" if x.chant else "")
        if x.chant:
            pdf.ecrire(references(x.chant), 9, gris=GRIS)
            pdf.ecrire(x.texte, 10)
        pdf.ln(2)
    return pdf


def feuille_chants(acces):
    """Format réglé dans les réglages ; en livret, des A5 posés deux par face d'une feuille A4 paysage."""
    reglage = Instance.objects.get().feuille_chants
    sortie, ecrit = BytesIO(), PdfWriter()
    if reglage == "livret":
        pages = list(contenu(acces, "A5").pages)
        pages += [None] * (-len(pages) % 4)  # une feuille pliée porte quatre pages
        n = len(pages)
        for k in range(n // 4):  # recto : dernière | première ; verso : deuxième | avant-dernière
            for gauche, droite in ((n - 1 - 2 * k, 2 * k), (2 * k + 1, n - 2 - 2 * k)):
                if pages[gauche] is None and pages[droite] is None:
                    continue  # face entièrement blanche : rien à imprimer
                face = PageObject.create_blank_page(width=842, height=595)
                for page, decalage in ((pages[gauche], 0), (pages[droite], 421)):
                    if page is not None:
                        face.merge_transformed_page(page, Transformation().translate(decalage, 0))
                ecrit.add_page(face)
    else:
        for page in contenu(acces, reglage.upper()).pages:
            ecrit.add_page(page)
    ecrit.write(sortie)
    sortie.seek(0)
    return sortie
