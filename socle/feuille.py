"""Page A4 imprimable, aux couleurs de l'instance : page de garde d'un programme, affiche d'un orgue."""

from io import BytesIO
from pathlib import Path

from fpdf import FPDF

POLICES = Path(__file__).parent / "polices"
GRIS = 95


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

    def logo(self, instance):
        if instance.logo and instance.logo.storage.exists(instance.logo.name):
            with instance.logo.open() as logo:
                self.image(BytesIO(logo.read()), w=60, h=22, keep_aspect_ratio=True)
            self.ln(4)
