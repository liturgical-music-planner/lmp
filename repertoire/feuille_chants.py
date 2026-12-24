"""Feuille de chants d'un office : le programme en couverture, puis les paroles des chants (réglage de l'instance)."""

import re
from io import BytesIO

from django.utils.formats import date_format
from django.utils.timezone import localtime
from pypdf import PageObject, PdfReader, PdfWriter, Transformation

from socle.feuille import GRIS
from socle.models import Instance
from socle.templatetags.socle import PAROLES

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


def couplets(texte):
    """Couplets, lignes, mots : un mot est une liste de (texte, style), style « B », « I », « BI » ou vide."""
    for bloc in PAROLES.parse(texte):
        if bloc.type != "inline":
            continue
        lignes, gras, italique = [[[]]], 0, 0
        for jeton in bloc.children:
            if jeton.type.startswith("strong_"):
                gras += jeton.nesting
            elif jeton.type.startswith("em_"):
                italique += jeton.nesting
            elif jeton.type in ("softbreak", "hardbreak"):
                lignes.append([[]])
            else:
                for mot, espace in re.findall(r"([^ ]*)( *)", jeton.content):
                    style = "B" * bool(gras) + "I" * bool(italique)
                    if mot + espace:
                        lignes[-1][-1].append((mot + espace, style))
                    if espace:
                        lignes[-1].append([])
        yield lignes


def couper(pdf, lignes, taille):
    """Les lignes, repliées à la largeur de la page."""
    sortie = []
    for mots in lignes:
        sortie.append([])
        reste = pdf.epw
        for mot in mots:
            largeurs = []
            for texte, style in mot:
                pdf.set_font("Figtree", style.replace("I", ""), taille)
                largeurs.append(pdf.get_string_width(texte))
            # shortcut: un mot plus large que la page déborde ; le couper si le cas se présente
            if sum(largeurs) > reste and sortie[-1]:
                sortie.append([])
                reste = pdf.epw
            for (texte, style), largeur in zip(mot, largeurs):
                if sortie[-1] and sortie[-1][-1][1] == style:  # un seul tracé par suite de même style
                    avant, _style, l = sortie[-1].pop()
                    texte, largeur = avant + texte, l + largeur
                sortie[-1].append((texte, style, largeur))
            reste -= sum(largeurs)
    return sortie


def imprimer(pdf, lignes, taille):
    hauteur = taille * 0.3528 * 1.35
    for ligne in lignes:
        if pdf.get_y() + hauteur > pdf.page_break_trigger:
            pdf.add_page()
        x, base = pdf.l_margin, pdf.get_y() + hauteur * 0.75
        for texte, style, largeur in ligne:
            pdf.set_font("Figtree", style.replace("I", ""), taille)
            pdf.set_text_color(0)
            # Figtree n'est fourni qu'en romain : l'italique est le romain penché.
            with pdf.skew(ax=12 if "I" in style else 0, x=x, y=base):
                pdf.text(x, base, texte)
            x += largeur
        pdf.set_y(pdf.get_y() + hauteur)


def paroles(acces, format):
    """Pages des paroles, une fois par chant, dans l'ordre du programme ; aucune si aucun chant n'en a."""
    chants = {x.chant_id: x.chant for x in lignes_du_programme(acces) if x.chant and x.chant.paroles.strip()}
    if not chants:
        return []
    pdf = feuille(str(acces.office), format, 12 if format == "A5" else 18)
    for chant in chants.values():
        titre = couper(pdf, [[[(mot, "B")] for mot in re.findall(r"[^ ]+ *", str(chant))]], 12)
        for n, couplet in enumerate(couplets(chant.paroles)):
            couplet = couper(pdf, couplet, 11)
            # Un couplet (le premier avec son titre) passe entier à la page suivante s'il ne tient plus ici.
            besoin = len(couplet) * 11 * 0.3528 * 1.35 + (0 if n else len(titre) * 12 * 0.3528 * 1.35)
            if pdf.get_y() + besoin > pdf.page_break_trigger and pdf.get_y() > pdf.t_margin:
                pdf.add_page()
            if not n:
                imprimer(pdf, titre, 12)
            imprimer(pdf, couplet, 11)
            pdf.ln(2)
        pdf.ln(4)
    return list(PdfReader(BytesIO(bytes(pdf.output()))).pages)


def feuille_chants(acces):
    """Format réglé dans les réglages ; en livret, des A5 posés deux par face d'une feuille A4 paysage."""
    instance = Instance.objects.get()
    reglage = instance.feuille_chants
    format = "A5" if reglage == "livret" else reglage.upper()
    pages = list(contenu(acces, format).pages)
    if instance.feuille_paroles:
        pages += paroles(acces, format)
    sortie, ecrit = BytesIO(), PdfWriter()
    if reglage == "livret":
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
        for page in pages:
            ecrit.add_page(page)
    ecrit.write(sortie)
    sortie.seek(0)
    return sortie
