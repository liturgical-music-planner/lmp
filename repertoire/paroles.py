"""Paroles d'un chant, relevées dans le texte d'un PDF gravé. Un PDF scanné n'est qu'une image : rien à y lire."""

import logging
import re

PAGES_MAX = 10  # une partition plus longue ne ferait qu'attendre la personne qui la dépose
MOTS_MIN = 30  # en dessous, ce ne sont que le titre et les auteurs

# Lettres par lesquelles les polices de musique dessinent notes, clés et silences.
NOTES = re.compile(r"[œŒëìíîúùÏÎÂ˙ƒ]")
LETTRE = re.compile(r"[^\W\d_]")
MOT = re.compile(r"[^\W\d_]{2,}")
TIRET = r"(?<=[a-zà-ÿœ])(?:\s+-[\s-]*|-[\s-]+)(?=[a-zà-ÿœ])"


def relever(feuilles):
    """`feuilles` : fonction qui donne les pages. Un texte illisible ne doit pas empêcher d'enregistrer la partition."""
    try:
        textes = [page.extract_text() for page in feuilles()[:PAGES_MAX]]
    except Exception:  # pypdf laisse passer des erreurs de toutes sortes
        logging.getLogger(__name__).info("Paroles illisibles", exc_info=True)
        return ""
    texte = nettoyer("\n".join(textes))
    return texte if len(MOT.findall(texte)) >= MOTS_MIN else ""


def nettoyer(texte):
    """Retire les signes de musique et réunit les syllabes : « Te ro -ga-mus » donne « Te rogamus »."""
    lignes = []
    for ligne in texte.replace("\x00", "").splitlines():
        # Les bémols à la clé se lisent « bbb », un accord « W ».
        mots = [m for m in ligne.split() if set(m) <= {"-"} or (not set(m) <= {"b", "W"} and LETTRE.search(NOTES.sub("", m)))]
        ligne = " ".join(mots)
        if re.search(TIRET, ligne):  # ligne chantée : ses autres tirets séparent aussi des syllabes
            ligne = re.sub(r"(?<=[a-zà-ÿœ])-(?=[a-zà-ÿœ])", "", re.sub(TIRET, "", ligne))
        if "www." not in ligne and (MOT.search(ligne) or ligne.endswith("-")):
            lignes.append(ligne)
    return re.sub(TIRET, "", "\n".join(lignes)).strip()
