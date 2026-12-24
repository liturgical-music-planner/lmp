"""Habillage commun des PDF de l'application : programme, feuille de chants, affiche d'un orgue."""

import re
from io import BytesIO
from pathlib import Path

from django.utils.translation import gettext as _
from fpdf import FPDF

from .emails import VARIABLE

POLICES = Path(__file__).parent / "polices"
GRIS = 95
# Variables des modèles d'en-tête modifiables par l'instance (`Instance.entete_programme`).
VARIABLES = ("logo", "equipe", "titre", "celebration", "date", "lieu", "langues", "livret")


def entete_origine():
    return "\n".join(("{logo}", _("Programme des chants"), "{titre}", "{celebration}", "{date} · {lieu} · {langues}"))


# Page de garde des recueils personnalisés (`Instance.couverture_recueil`).
VARIABLES_COUVERTURE = ("logo", "equipe", "titre", "lieu", "date", "livret")


def couverture_origine():
    return "\n".join(("{logo}", "{equipe}", "", "", "", "", "{titre}", "", "", "", "", "{lieu}", "{date}", "", "", "", "", "{livret}"))


def variables_inconnues(modele, permises=VARIABLES):
    return sorted(set(VARIABLE.findall(modele)) - set(permises))


class Feuille(FPDF):
    def __init__(self, titre, format="A4", marge=18):
        super().__init__(format=format)
        self.set_title(titre)
        self.add_font("Figtree", "", POLICES / "Figtree-Regular.ttf")
        self.add_font("Figtree", "B", POLICES / "Figtree-Bold.ttf")
        self.set_margin(marge)
        self.set_auto_page_break(True, marge)
        self.add_page()

    def ecrire(self, texte, taille, style="", gris=0, hauteur=1.35, align="L"):
        self.set_font("Figtree", style, taille)
        self.set_text_color(gris)
        self.multi_cell(0, taille * 0.3528 * hauteur, texte, align=align, new_x="LMARGIN", new_y="NEXT")

    def logo(self, instance, echelle=1):
        if instance.logo and instance.logo.storage.exists(instance.logo.name):
            with instance.logo.open() as logo:
                self.image(BytesIO(logo.read()), x="C", w=60 * echelle, h=22 * echelle, keep_aspect_ratio=True)
            self.ln(4 * echelle)

    def entete(self, instance, modele, valeurs, echelle=1):
        """`modele` : une ligne par ligne d'en-tête ; une ligne dont une variable est vide disparaît.
        Sur une ligne « a · b », seule la partie dont la variable est vide disparaît.

        `valeurs` remplace au besoin l'équipe de l'instance ; `logo` à False le retire.
        """
        valeurs = {"logo": True, "equipe": instance.intitule} | valeurs
        for ligne in modele.strip().split("\n"):
            ligne = ligne.strip()
            if not ligne:
                self.ln(3)
                continue
            if "{logo}" in ligne and valeurs["logo"]:
                self.logo(instance, min(echelle, 1))
            ligne = ligne.replace("{logo}", "").strip()
            ligne = " · ".join(p for p in ligne.split(" · ") if all(valeurs.get(n) for n in VARIABLE.findall(p)))
            noms = VARIABLE.findall(ligne)
            if not ligne:
                continue
            taille, style, gris = (22, "B", 0) if "titre" in noms else (11, "", GRIS) if noms else (14, "B", 0)
            self.ecrire(VARIABLE.sub(lambda m: str(valeurs.get(m[1], m[0])), ligne), taille * echelle, style, gris, align="C")
