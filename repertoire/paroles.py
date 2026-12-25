"""Paroles d'un chant, relevées dans une partition PDF.

La mise en page compte plus que le texte : chaque mot est lu avec sa place, par `pdftotext` ou, pour
une page scannée, par `tesseract`. Sous la portée, les lignes superposées (couplets, langues) sont
suivies d'une portée à la suivante et leurs syllabes recollées. Ailleurs, le texte est pris tel quel,
colonne après colonne. Titres, accords, crédits, repères et numéros de page sont écartés.

Essai sur un fichier, hors de l'application : `python3 repertoire/paroles.py partition.pdf`.
"""

import csv
import html
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import namedtuple
from itertools import islice
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median

PAGES_MAX = 10  # une partition plus longue ne ferait qu'attendre la personne qui la dépose
MOTS_MIN = 4
DUREE_MAX = 180  # secondes d'OCR pour un document
LANGUES_OCR = ("fra", "lat", "ita", "spa", "eng", "deu", "nld")

# Un seul relevé par image à la fois : le serveur reste disponible.
FILE = ThreadPoolExecutor(max_workers=1)

Mot = namedtuple("Mot", "x0 y0 x1 y1 t conf")

# Lettres par lesquelles les polices de musique dessinent notes, clés et silences.
NOTES = re.compile(r"[œŒëìíîúùÏÎÂ˙ƒ♩♪♭♮♯]")
LETTRE = re.compile(r"[^\W\d_]")
MOT = re.compile(r"[^\W\d_]{2,}")
TIRETS = {"-", "–", "—", "‐", "="}
PRONOMS = "nous|vous|toi|moi|lui|leur|ci|là|on|il|elle|ils|je|tu|ce|même"
NOTE = r"(?:Do|Ré|Mi|Fa|Sol|La|Si|[A-G])[♭♯#b]?(?:m|maj|sus|dim|min)?[\d♭♯#♮]*"
ACCORD = re.compile(rf"(?:{NOTE}(?:/{NOTE})?)+|m|b|#|\d")
# Les signes ℟ et ℣, tels que les polices les rendent.
APPELS = {"R/", "℟", "R", "V", "℣", "F", "f"}
NUMEROTE = re.compile(r"\W*\d+\. [^a-zà-ÿ]{3,}$")  # « 8. SANCTUS »
REPERE = re.compile(
    r"(?:(?:refrain|couplets?|versets?|strophes?|antienne|soliste|solistes|solo|tutti|tous|puis|chorale|assembl[ée]e|orgue|ad|lib"
    r"|contrechant|vocal|harmonisation|du|formule|piste|[IVXl]+)\W*)+",
    re.I,
)
SECTION = re.compile(r"\W*(refrain|couplets?|versets?|strophes?)\b", re.I)
CREDIT = re.compile(
    r"©|www\.|\bADF\b|\bÉd\.|\b(Texte|Musique|Paroles|Harmonisation|Adaptation|Traducteurs?|Arrangement)\b[^.!?]{0,40}:"
    r"|refrain sera|doublé|verset liturgique|Contrechant|Vocalise"
    r"|(^| )[TM]\. ?[A-ZÉ]|[–-] ?[ABC]( ?, ?[ABC])*$|^\([^)]*\)( \w{1,2})?$|♩|[=] ?\d{2}"
)
LANGUE = re.compile(r"(?i:fr|it|es|en|de|dt|nl|nd|la)")
# Étiquette du néerlandais, et notation musicale lue comme du texte : « &c » (clé), « ∑ », « h . ; h . », « q q q h ».
DECHETS = re.compile(r"\b(?:Ndl|NDL)\b|&c(?!\w)|∑|(?<![\w'’-])(?=[h ]*q(?![\w'’-])|h ?\.)(?:[hq](?![\w'’-])[ .;]*)+")
ACCOMPAGNEMENT = re.compile(r"\W*accompagnement des (?:couplets|refrains?)\W*", re.I)


def relever(feuilles, ocr=False, titre=""):
    """`feuilles` : fonction qui donne les pages. Un PDF illisible ne doit pas empêcher d'enregistrer la partition."""
    try:
        from pypdf import PdfWriter

        ecrit = PdfWriter()
        for page in islice(feuilles(), PAGES_MAX):
            ecrit.add_page(page)
        with tempfile.TemporaryDirectory() as dossier:
            chemin = Path(dossier, "p.pdf")
            ecrit.write(chemin)
            return lire(chemin, ocr, titre)
    except Exception:  # pypdf laisse passer des erreurs de toutes sortes
        logging.getLogger(__name__).info("Paroles illisibles", exc_info=True)
        return ""


def ocr_possible():
    return bool(shutil.which("tesseract") and shutil.which("pdftoppm"))


def lancer(*commande, delai=30):
    # Jamais de shell : le PDF vient d'un utilisateur. Deux fils au plus pour tesseract.
    return subprocess.run(commande, capture_output=True, check=True, timeout=delai, env=os.environ | {"OMP_THREAD_LIMIT": "2"}).stdout.decode(
        "utf-8", "replace"
    )


def lire(chemin, ocr=False, titre=""):
    sortie = lancer("pdftotext", "-bbox", "-l", str(PAGES_MAX), str(chemin), "-")
    pages = []
    for largeur, hauteur, corps in re.findall(r'<page width="([\d.]+)" height="([\d.]+)">(.*?)</page>', sortie, re.S):
        mots = [
            Mot(float(a), float(b), float(c), float(d), html.unescape(t), 100)
            for a, b, c, d, t in re.findall(r'<word xMin="([-\d.]+)" yMin="([-\d.]+)" xMax="([-\d.]+)" yMax="([-\d.]+)">(.*?)</word>', corps)
        ]
        pages.append((float(largeur), float(hauteur), mots[:5000]))
    if ocr and ocr_possible():
        fin = time.monotonic() + DUREE_MAX
        installees = lancer("tesseract", "--list-langs").split()
        langues = "+".join(l for l in LANGUES_OCR if l in installees)
        for n, (_l, _h, mots) in enumerate(pages):
            if sum(bool(MOT.search(NOTES.sub("", m.t))) for m in mots) < MOTS_MIN and time.monotonic() < fin:
                try:
                    pages[n] = reconnaitre(chemin, n + 1, langues, max(10, fin - time.monotonic()))
                except subprocess.SubprocessError:
                    logging.getLogger(__name__).info("OCR abandonné, page %d", n + 1, exc_info=True)
    texte = composer(pages, titre)
    return texte if len(MOT.findall(texte)) >= MOTS_MIN else ""


def reconnaitre(chemin, numero, langues, delai):
    image = chemin.with_name(f"page{numero}")
    # -scale-to : l'image reste bornée quelle que soit la taille annoncée de la page.
    lancer("pdftoppm", "-f", str(numero), "-l", str(numero), "-scale-to", "2400", "-gray", "-png", "-singlefile", str(chemin), str(image), delai=delai)
    sortie = lancer("tesseract", f"{image}.png", "stdout", "-l", langues or "eng", "tsv", delai=delai)
    mots, largeur, hauteur = [], 1, 1
    for c in csv.DictReader(io.StringIO(sortie), delimiter="\t", quoting=csv.QUOTE_NONE):
        x, y, w, h = (int(c[k]) for k in ("left", "top", "width", "height"))
        if c["level"] == "1":
            largeur, hauteur = w, h
        elif c["level"] == "5" and (t := (c["text"] or "").strip()) and (float(c["conf"]) >= 20 or t in TIRETS):
            mots.append(Mot(x, y, x + w, y + h, t, float(c["conf"])))
    return largeur, hauteur, mots


def rangees(mots):
    """Mots d'une même ligne, de gauche à droite. De proche en proche : une page scannée penche."""
    lignes = []
    for m in sorted(mots, key=lambda m: m.x0):
        milieu = (m.y0 + m.y1) / 2
        proches = [l for l in lignes if abs((l[-1].y0 + l[-1].y1) / 2 - milieu) < 0.45 * max(m.y1 - m.y0, l[-1].y1 - l[-1].y0)]
        if proches:
            min(proches, key=lambda l: abs((l[-1].y0 + l[-1].y1) / 2 - milieu)).append(m)
        else:
            lignes.append([m])
    return sorted(lignes, key=haut)


def haut(ligne):
    return median(m.y0 for m in ligne)


def bas(ligne):
    return median(m.y1 for m in ligne)


def grouper(lignes, pas):
    """Lignes dont les hauts se suivent à moins de `pas` : la hauteur lue varie trop d'un mot à l'autre pour mesurer le blanc."""
    blocs = []
    for ligne in lignes:
        if blocs and haut(ligne) - haut(blocs[-1][-1]) < pas:
            blocs[-1].append(ligne)
        else:
            blocs.append([ligne])
    return blocs


def chantee(ligne, h):
    """Des syllabes sous une portée : tirets détachés ou grands blancs répétés."""
    # Sous une portée, le tiret flotte au large ; dans une phrase, il n'est séparé que d'une espace.
    tirets = sum(len(m.t) > 1 and (m.t.startswith("-") or m.t.endswith("-")) for m in ligne)
    tirets += sum(
        m.t in TIRETS and max(m.x0 - a.x1 if a else 0, b.x0 - m.x1 if b else 0) > 0.4 * h
        for a, m, b in zip([None, *ligne], ligne, [*ligne[1:], None])
    )
    blancs = sum(b.x0 - a.x1 > 2.5 * h for a, b in zip(ligne, ligne[1:]))
    # Gravure serrée lue par l'OCR : les tirets restent collés aux syllabes.
    serres = sum(len(re.findall(r"(?<=[a-zà-ÿ])[-=](?=[a-zà-ÿ])", m.t)) for m in ligne if m.conf < 100)
    return serres >= 3 or tirets >= 2 or (tirets >= 1 and blancs >= 1) or (blancs >= 3 and len(ligne) >= 5)


def empilees(bloc, largeur):
    """Sans les lignes qui commencent loin à droite des autres : une autre voix, pas un couplet de plus."""
    gauche = median(l[0].x0 for l in bloc)
    return [l for l in bloc if l[0].x0 - gauche <= 0.4 * largeur] if len(bloc) > 2 else bloc


def normal(texte):
    return " ".join(MOT.findall(texte.casefold()))


def utiles(lignes, h, largeur, hauteur, titre):
    """Écarte tout ce qui n'est pas chanté. Rend (lignes gardées, ordonnées des repères de section)."""
    gardees, coupures = [], []
    tailles = [median(m.y1 - m.y0 for m in l) for l in lignes]
    textes = [" ".join(m.t for m in l) for l in lignes]
    grands = [
        n
        for n, l in enumerate(lignes)
        if haut(l) < 0.3 * hauteur and (tailles[n] > 1.35 * h and MOT.search(textes[n]) or NUMEROTE.match(textes[n]))
    ]
    for n, ligne in enumerate(lignes):
        texte = textes[n]
        sans_notes = NOTES.sub("", texte)
        isolee = (n == 0 or haut(ligne) - bas(lignes[n - 1]) > 2.5 * h) or (n == len(lignes) - 1)
        # « 1. » précédé de ce que l'OCR a lu dans la clé ou l'indication de tempo.
        while len(ligne) > 2 and ligne[0].conf < 100 and len(ligne[0].t) <= 3 and re.match(r"\d\.", ligne[1].t + ligne[2].t):
            ligne = ligne[1:]
        if SECTION.match(texte) and ligne[0].x0 < 0.3 * largeur:  # à droite, il tombe au milieu d'une portée
            coupures.append(haut(ligne))
        if (
            n in grands
            or (grands and n < grands[0])  # surtitre
            or (n - 1 in grands and len(ligne) <= 6 and not re.match(r"\d|.*[.!?;,]$", texte) and not chantee(ligne, h))
            or CREDIT.search(texte)
            or ACCOMPAGNEMENT.fullmatch(texte)
            or re.match(r"[^a-zà-ÿ]{6,} \d{1,3}( \w{1,3})?$", texte)  # « JOIE SUR TERRE 4 », titre d'un recueil
            or REPERE.fullmatch(re.sub(r"^\W+|( \w)+$", "", texte))
            or all(ACCORD.fullmatch(m.t) or REPERE.fullmatch(m.t) or not LETTRE.search(NOTES.sub("", m.t)) for m in ligne)
            or (haut(ligne) > 0.9 * hauteur and isolee and len(ligne) <= 6)  # pied de page
            or (titre and haut(ligne) < 0.2 * hauteur and normal(texte) == normal(titre))
            or not re.search(r"([^\W\d_])(?!\1)[^\W\d_]|^[AÀÔOôàay]\b", sans_notes)  # « bb » : des bémols
        ):
            continue
        elif min(m.conf for m in ligne) < 100 and illisible(ligne):
            continue
        else:
            gardees.append(ligne)
    return gardees, coupures


def illisible(ligne):
    """Ce que l'OCR croit lire dans les notes et les portées."""
    mots = [m for m in ligne if m.t not in TIRETS]
    seules = sum(len(LETTRE.findall(m.t)) <= 1 for m in mots)
    if not mots or seules > len(mots) / 2 or all(len(m.t) <= 2 and m.t.isupper() for m in mots):
        return True
    conf = sum(m.conf for m in mots) / len(mots)
    return conf < 68 or conf < 85 and not any(re.search(r"[^\W\d_]{4}", m.t) for m in mots)


def colonnes(mots, h):
    """Paragraphes d'un texte hors portée : bandes largement séparées, puis colonnes."""
    if not mots:
        return []
    bandes = grouper(rangees(mots), 6 * h)
    if len(bandes) > 1:
        return [p for bande in bandes for p in colonnes([m for l in bande for m in l], h)]
    droite = 0
    for m in sorted(mots, key=lambda m: m.x0):
        if droite and m.x0 - droite > 2 * h:
            gauche = [a for a in mots if a.x0 < m.x0]
            reste = [a for a in mots if a.x0 >= m.x0]
            if len(rangees(gauche)) > 2 and len(rangees(reste)) > 2:
                return colonnes(gauche, h) + colonnes(reste, h)
        droite = max(droite, m.x1)
    return grouper(rangees(mots), 1.9 * h)


def recoller(mots):
    """« Te ro - ga - mus » donne « Te rogamus »."""
    sortie, colle = [], False
    for m in mots:
        if m in TIRETS or set(m) <= {"-", "_"}:
            colle = colle or "-" in m or m in TIRETS
            continue
        debut, fin = m.startswith("-"), m.endswith("-")
        m = re.sub(r"^A[I|](?=[a-zé])", "Al", m.strip("-_"))  # « AIleluia »
        if suffixe := re.match(r"\d\. ?[-–]+(?=[^\W\d_])", m):  # « 2.-teur » : la fin d'un mot, au couplet 2
            m, debut = m[suffixe.end() :], True
        # Un trait d'union collé sépare aussi des syllabes, sauf « Fais-nous ».
        if not re.fullmatch(rf"[^-]+-(?:{PRONOMS})\W*", m, re.I):
            m = re.sub(r"(?<=[^\W\d_])[-_]+(?=[^\W\d_])", "", m)
        if (colle or debut) and sortie and LETTRE.search(sortie[-1][-1:]):
            sortie[-1] += m
        elif m:
            sortie.append(m)
        colle = fin
    return " ".join(sortie), colle


def composer(pages, titre=""):
    """Des pages (largeur, hauteur, mots) au texte : un paragraphe par couplet, refrain ou langue, dans l'ordre imprimé."""
    paragraphes, suite = [], []  # suite : lignes superposées en cours, [[texte, mot inachevé]]

    def clore():
        paragraphes.extend(texte for texte, _colle in suite)
        suite.clear()

    for largeur, hauteur, mots in pages:
        # Les signes de musique isolés ; « œ » reste dans « cœur ».
        mots = [m for m in mots if m.t.strip() and (not LETTRE.search(m.t) or LETTRE.search(NOTES.sub("", m.t)) and not re.fullmatch("n{2,}", m.t))]  # « nnn » : un trait de prolongation
        if not mots:
            continue
        h = median(m.y1 - m.y0 for m in mots if LETTRE.search(m.t)) if any(LETTRE.search(m.t) for m in mots) else 1
        lignes, coupures = utiles(rangees(mots), h, largeur, hauteur, titre)
        blocs = [b for b in grouper(lignes, 2.1 * h) if any(chantee(l, h) for l in b)]
        blocs = [empilees(b, largeur) for b in blocs]
        dans = {m for b in blocs for l in b for m in l}
        reste = [m for l in lignes for m in l if m not in dans]
        avant = float("-inf")
        for bloc in [*blocs, None]:
            limite = haut(bloc[0]) if bloc else float("inf")
            prose = colonnes([m for m in reste if avant <= m.y0 < limite], h)
            # « ? F » : le signe ℟ en fin de phrase.
            prose = ["\n".join(re.sub(r"(?<=[?!.;:]) [Ff℟]$|^[.·‘*] ", "", " ".join(m.t for m in l)) for l in p) for p in prose]
            # Une bribe entre deux portées aux mêmes numéros de couplet : lue dans la musique, elle ne coupe pas le chant.
            bribe = bloc and len(prose) == 1 and "\n" not in prose[0] and len(prose[0].split()) <= 6
            # Numéros de couplet en tête de ligne : ils disent quel couplet se poursuit, même si une ligne parasite s'est glissée.
            numeros = [re.match(r"\d", l[0].t) for l in bloc] if bloc else []
            couplets = [next((i for i, (t, _c) in enumerate(suite) if n and t.startswith(n[0])), None) for n in numeros]
            suivis = bool(couplets) and None not in couplets and len(set(couplets)) == len(couplets)
            if bribe and suivis:
                prose = []
            if any(MOT.search(p) for p in prose):
                clore()
                paragraphes.extend(prose)
            if bloc is None:
                break
            if any(avant <= c <= limite for c in coupures):
                clore()
            avant = limite
            textes = [[m.t for m in l] for l in bloc]
            if len(textes) > 2 and sum(bool(LANGUE.fullmatch(t[0])) for t in textes) > len(textes) / 2:
                # Une étiquette mal lue (« Ir » pour « It ») reste reconnaissable à son blanc.
                textes = [
                    t[1:] if LANGUE.fullmatch(t[0]) or (len(t[0]) <= 3 and len(l) > 1 and l[1].x0 - l[0].x1 > h) else t
                    for t, l in zip(textes, bloc)
                ]
            # Un nouveau refrain (« R/ ») ou un autre nombre de lignes : une autre partie du chant.
            if not suivis and (len(textes) != len(suite) or textes[0][0] in ("R/", "℟")):
                clore()
            for n, t in enumerate(textes):
                t = t[1:] if t[0] in APPELS else t
                if not t:
                    continue
                n = couplets[n] if suivis and suite else n
                if n < len(suite):  # le numéro du couplet n'est écrit qu'en tête
                    t = t[1:] if t and re.fullmatch(r"[\dl]{1,2}[.;:,]?[-–]?", t[0]) else t
                    ancien, colle = suite[n]
                    texte, fin = recoller(t)
                    if texte:
                        joint = colle or (t[0] in TIRETS or t[0].startswith("-"))
                        suite[n] = [ancien + ("" if joint else "\n") + texte, fin]
                    else:
                        suite[n][1] = colle or fin
                else:
                    suite.append(list(recoller(t)))
    clore()
    paragraphes = ["\n".join(filter(None, (" ".join(DECHETS.sub("", l).split()) for l in p.split("\n")))) for p in paragraphes]
    return "\n\n".join(p for p in paragraphes if MOT.search(p))


if __name__ == "__main__":
    print(lire(Path(sys.argv[1]), ocr=True))
