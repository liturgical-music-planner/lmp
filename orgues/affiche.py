"""Affiche à imprimer pour la tribune : le QR code de la page publique de signalement d'un orgue."""

from io import BytesIO

import segno
from django.utils.translation import gettext as _

from socle.feuille import GRIS, Feuille
from socle.models import Instance

COTE = 125  # mm


def affiche(orgue, adresse):
    instance = Instance.objects.get()
    pdf = Feuille(orgue.nom)
    pdf.logo(instance)
    pdf.ecrire(instance.intitule, 11, gris=GRIS)
    pdf.ecrire(orgue.nom, 30, "B")
    pdf.ecrire(str(orgue.lieu), 14, gris=GRIS)
    pdf.ln(7)
    pdf.set_draw_color(215)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.ln(9)
    pdf.ecrire(_("Un problème sur cet orgue ?"), 24, "B", align="C")
    pdf.ecrire(_("Scannez ce code avec votre téléphone pour le signaler."), 14, align="C")
    pdf.ln(5)
    code = BytesIO()
    segno.make(adresse, error="m").save(code, kind="png", scale=20)
    pdf.image(code, x=(pdf.w - COTE) / 2, w=COTE)
    pdf.ln(3)
    pdf.ecrire(_("Sans compte à créer."), 12, gris=GRIS, align="C")
    pdf.ln(3)
    pdf.ecrire(adresse, 9, gris=GRIS, align="C")
    if instance.orgue_contact and instance.orgue_contact_affiche:
        pdf.ln(3)
        pdf.ecrire(_("Contact : %s") % instance.orgue_contact, 12, align="C")
    return BytesIO(bytes(pdf.output()))
