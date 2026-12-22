"""Feuille de chants d'un office : titres, références et notes, jamais le texte des chants."""

from io import BytesIO

from django.utils.formats import date_format
from django.utils.timezone import localtime
from pypdf import PageObject, PdfReader, PdfWriter, Transformation

from socle.feuille import GRIS, Feuille
from socle.models import Instance

from .livret import lignes_du_programme, references


def contenu(acces, format):
    instance, office = Instance.objects.get(), acces.office
    pdf = Feuille(str(office), format=format, marge=12 if format == "A5" else 18)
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
    return PdfReader(BytesIO(bytes(pdf.output())))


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
