"""PDF d'un programme pour une personne : page de garde avec sommaire, puis ses partitions dans l'ordre."""

import logging
from datetime import timedelta
from io import BytesIO

from django.utils.formats import date_format
from django.utils.timezone import localdate, localtime
from django.utils.translation import gettext as _
from fpdf import FPDF
from pypdf import PdfReader, PdfWriter, Transformation

from planning.liturgie import calendrier, choix
from socle.feuille import GRIS, POLICES, Feuille, couverture_origine, entete_origine
from socle.models import Instance, Utilisateur

from .models import Partition, relier
from .pdf import assembler, pages
from .programme import partition_commune


def partitions(acces, lignes):
    """Pour chaque chant : la sienne, sinon celle de sa fonction dans cet office, sinon celle du programme.

    Rien pour une ligne qui reprend la partition d'une autre (voir `reprises`), sauf si la personne a la sienne.
    """
    chants = [x.chant_id for x in lignes if x.chant_id]
    toutes = Partition.objects.filter(chant__in=chants).select_related("reference__recueil")
    miennes, reservees = {}, {}
    if isinstance(acces.titulaire, Utilisateur):
        miennes = {p.chant_id: p for p in toutes.filter(proprietaire=acces.titulaire).order_by("pk")}  # la plus récente
    for p in toutes.filter(etat=Partition.Etat.PUBLIEE, fonctions__in=acces.fonctions).order_by("-pk"):
        reservees[p.chant_id] = p
    trouvees = [x.chant_id and (miennes.get(x.chant_id) or reservees.get(x.chant_id) or x.partition) for x in lignes]
    for x, partition in zip(lignes, trouvees):
        if partition:
            x.source = None
    return trouvees


def reprises(lignes, trouvees):
    """{ligne: (ligne qui imprime déjà ses pages, décalage dans celles-ci)} : partition reprise, ou mêmes pages d'un recueil pour un autre chant."""
    sortie, imprimees = {}, []
    for n, partition in enumerate(trouvees):
        if not (r := partition and partition.reference):
            continue
        for k, autre in imprimees:
            meme = autre.recueil_id == r.recueil_id and autre.chant_id != r.chant_id
            if meme and autre.premiere <= r.premiere and r.derniere <= autre.derniere:
                sortie[n] = k, r.premiere - autre.premiere
                break
        else:
            imprimees.append((n, r))
    for n, x in enumerate(lignes):
        if x.source:
            source = lignes.index(x.source)
            sortie[n] = sortie.get(source, (source, 0))
    return sortie


def feuilles(partition):
    """Un fichier perdu ou abîmé ne prive pas des autres partitions : la page de garde le signale."""
    if not partition:
        return []
    try:
        return list(PdfReader(assembler(pages(partition))).pages)  # l'erreur éventuelle survient ici, à la copie
    except Exception:  # pypdf laisse passer des erreurs de toutes sortes
        logging.getLogger(__name__).exception("Partition %s illisible", partition.pk)
        return []


def programmes(liste):
    """Un seul PDF : le programme seul de chaque office (ou celui fait hors de l'application), l'un après l'autre.

    Vide (None) si aucun n'est lisible.
    """
    ecrit, sortie = PdfWriter(), BytesIO()
    dates = [localdate(acces.office.debut) for acces in liste]
    jours = calendrier(min(dates), max(dates) + timedelta(days=1)) if dates else None  # une seule fois : près de la moitié du temps sinon
    for acces in liste:
        acces.jours = jours
        try:
            if acces.pdf:
                with acces.pdf.fichier.open() as fichier:
                    ecrit.append(BytesIO(fichier.read()))
            else:
                ecrit.append(livret(acces, "garde"))
        except Exception:  # un fichier perdu ou abîmé ne prive pas des autres programmes
            logging.getLogger(__name__).exception("Programme de l'office %s illisible", acces.office.pk)
    if not ecrit.pages:
        return None
    ecrit.write(sortie)
    sortie.seek(0)
    return sortie


def lignes_du_programme(acces):
    lignes = acces.programme.ligne_set.select_related("moment", "chant", "partition__reference__recueil").prefetch_related("chant__reference_set__recueil")
    return [x for x in relier(list(lignes)) if x.chant or x.texte or x.source]


def references(chant):
    """« Sigle numéro » dans chaque recueil où le chant figure."""
    return ", ".join(str(r) for r in chant.reference_set.all())


def disposer(contenus, avant, aere):
    """Pour chaque partition : (pages blanches à mettre avant, numéro de sa première page).

    `aere` : une partition de deux pages ou plus commence sur une page paire, à gauche d'une double page,
    pour qu'on la lise face à face ; sans cela, aucune page blanche n'est ajoutée.
    """
    numero, sortie = avant + 1, []
    for contenu in contenus:
        blanche = int(aere and len(contenu) > 1 and numero % 2 == 1)
        numero += blanche
        sortie.append((blanche, numero))
        numero += len(contenu)
    return sortie


def livret(acces, mode="simple"):
    """`mode` : « livret » (doubles pages face à face, pages blanches permises), « simple » ou « garde » (programme seul)."""
    lignes = lignes_du_programme(acces)
    trouvees = partitions(acces, lignes)
    reprise = reprises(lignes, trouvees)
    contenus = [[] if mode == "garde" or n in reprise else feuilles(p) for n, p in enumerate(trouvees)]

    def garde(debuts, avant):
        if mode == "garde":  # programme seul : sur une page autant que possible
            return sur_une_page(lambda e: page_de_garde(acces, lignes, None, avant, e))
        return PdfReader(BytesIO(bytes(page_de_garde(acces, lignes, debuts, avant).output())))

    signets = [" – ".join(str(t) for t in (x.nom_moment, x.chant or x.texte) if t) for x in lignes]
    return relie(contenus, reprise, mode == "livret", garde, signets)


def relie(contenus, reprise, aere, garde, signets):
    """La garde puis les partitions, numérotées. `garde(debuts, avant)` rend les pages de tête ; `signets` : un titre (ou None) par contenu."""

    def debuts_apres(avant):
        debuts = [d if c else None for (_b, d), c in zip(disposer(contenus, avant, aere), contenus)]
        for n, (source, decalage) in reprise.items():
            debuts[n] = debuts[source] and debuts[source] + decalage
        return debuts

    tete = garde(debuts_apres(1), 1)
    if len(tete.pages) > 1:  # le sommaire déborde : les numéros se décalent
        tete = garde(debuts_apres(len(tete.pages)), len(tete.pages))
    ecrit, sortie, blanches = PdfWriter(), BytesIO(), set()
    for page in tete.pages:
        ecrit.add_page(page)
    for contenu, (blanche, _debut) in zip(contenus, disposer(contenus, len(tete.pages), aere)):
        if contenu:
            for _i in range(blanche):
                blanches.add(len(ecrit.pages))
                ecrit.add_blank_page(contenu[0].mediabox.width, contenu[0].mediabox.height)
            for page in contenu:
                ecrit.add_page(page)
    for titre, debut in zip(signets, debuts_apres(len(tete.pages))):
        if titre and debut:
            ecrit.add_outline_item(titre, debut - 1)
    numeroter(ecrit, len(tete.pages), blanches)
    ecrit.write(sortie)
    sortie.seek(0)
    return sortie


def recueil_personnalise(recueil, utilisateur, mode="simple"):
    """PDF d'un recueil personnalisé : page de garde, sommaire, partitions. `mode` : comme pour `livret`."""
    lignes = list(recueil.lignes().prefetch_related("chant__reference_set__recueil"))
    lisibles = set(Partition.objects.visibles(utilisateur).filter(chantrecueil__recueil=recueil).values_list("pk", flat=True))
    plat, trouvees, places = [], [], []  # une entrée par partition ; `places` : celles de chaque chant
    for x in lignes:
        x.source = None
        commune = partition_commune(x.chant)
        choisies = sorted((p for p in x.partitions_choisies if p.pk in lisibles), key=lambda p: p != commune)  # la principale en tête
        places.append(range(len(plat), len(plat) + len(choisies)))
        plat += [x] * len(choisies)
        trouvees += choisies
    reprise = reprises(plat, trouvees)
    contenus = [[] if n in reprise else feuilles(p) for n, p in enumerate(trouvees)]
    illisibles = {n for n, c in enumerate(contenus) if not c and n not in reprise}
    illisibles |= {n for n, (source, _d) in reprise.items() if source in illisibles}
    signets = [None] * len(plat)
    for x, place in zip(lignes, places):
        if place:
            signets[place[0]] = str(x.chant)

    def garde(debuts, _avant):
        sommaire = [
            (x, next((debuts[n] for n in place if debuts[n]), None), any(n in illisibles for n in place))
            for x, place in zip(lignes, places)
        ]
        return PdfReader(BytesIO(bytes(couverture_et_sommaire(recueil, sommaire).output())))

    return relie(contenus, reprise, mode == "livret", garde, signets)


def couverture_et_sommaire(recueil, sommaire):
    """`sommaire` : (ligne, première page ou None, une partition illisible) pour chaque chant."""
    instance = Instance.objects.get()
    pdf = Feuille(recueil.titre)
    valeurs = {
        "titre": recueil.titre,
        "lieu": recueil.lieu,
        "date": date_format(recueil.date, "j F Y") if recueil.date else "",
        "livret": recueil.sous_titre,
    }
    pdf.entete(instance, instance.couverture_recueil or couverture_origine(), valeurs, 1.4)
    pdf.add_page()
    pdf.ecrire(_("Sommaire"), 16, "B")
    pdf.ln(4)
    for rang, (x, debut, illisible) in enumerate(sommaire, 1):
        textes = [(x.chant.signature, 9, "", GRIS), (references(x.chant), 9, "", GRIS)]
        if illisible:
            textes.append((_("Partition illisible : elle manque dans ce fichier."), 9, "", GRIS))
        elif not debut:
            textes.append((_("Pas de partition dans ce fichier."), 9, "", GRIS))
        rangee(pdf, str(rang), 12, debut and str(debut) or "–", [(str(x.chant), 11, "B", 0), *textes])
    return pdf


def rangee(pdf, gauche, retrait, numero, textes):
    """Une entrée de sommaire : filet, repère à gauche, textes, numéro de page à droite (None : aucun)."""
    if pdf.get_y() > pdf.h - 2 * pdf.b_margin:  # une ligne ne se coupe pas entre deux pages
        pdf.add_page()
    pdf.set_draw_color(215)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.ln(2)
    haut = pdf.get_y()
    pdf.set_font("Figtree", "", 10)
    pdf.set_text_color(GRIS)
    pdf.multi_cell(retrait - 4, 5.2, gauche, align="L", new_x="LMARGIN", new_y="NEXT")
    bas = pdf.get_y()
    if numero is not None:
        pdf.set_xy(pdf.w - pdf.r_margin - 16, haut)
        pdf.set_text_color(0)
        pdf.set_font("Figtree", "B", 11)
        pdf.cell(16, 5.2, numero, align="R")
    pdf.set_y(haut)
    for texte, taille, style, gris in textes:
        if texte:
            pdf.set_x(pdf.l_margin + retrait)
            pdf.set_font("Figtree", style, taille)
            pdf.set_text_color(gris)
            largeur = pdf.w - pdf.r_margin - 20 - pdf.get_x()
            pdf.multi_cell(largeur, taille * 0.47, texte, align="L", new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(max(bas, pdf.get_y()) + 2)


PASTILLE = 34, 18  # points


def numeroter(ecrit, avant, blanches=()):
    """Numéro de chaque page de partition, celui du sommaire, dans une pastille en haut à droite."""
    feuilles = ecrit.pages[avant:]
    if not feuilles:
        return
    largeur, hauteur = PASTILLE
    pdf = FPDF(unit="pt", format=PASTILLE)
    pdf.add_font("Figtree", "B", POLICES / "Figtree-Bold.ttf")
    pdf.set_margin(0)
    pdf.set_auto_page_break(False)
    pdf.set_font("Figtree", "B", 11)
    for numero in range(avant + 1, avant + 1 + len(feuilles)):
        pdf.add_page()
        with pdf.local_context(fill_opacity=0.65):
            pdf.set_fill_color(40)
            # À la moitié juste de la hauteur, fpdf2 n'arrondit plus.
            pdf.rect(0, 0, largeur, hauteur, style="F", round_corners=True, corner_radius=hauteur * 0.49)
        pdf.set_text_color(255)
        pdf.cell(largeur, hauteur, str(numero), align="C")
    for n, (feuille, pastille) in enumerate(zip(feuilles, PdfReader(BytesIO(bytes(pdf.output()))).pages), avant):
        if n in blanches:
            continue
        try:
            feuille.merge_transformed_page(pastille, coin(feuille))
        except Exception:  # pypdf laisse passer des erreurs de toutes sortes : mieux vaut une page sans numéro
            logging.getLogger(__name__).exception("Page impossible à numéroter")


def coin(feuille):
    """Place la pastille en haut à droite de la page telle qu'on la voit : recadrée, tournée, à toute échelle."""
    cadre, tour = feuille.cropbox, feuille.rotation % 360
    l, h = float(cadre.width), float(cadre.height)  # noqa: E741
    vue_l, vue_h = (h, l) if tour in (90, 270) else (l, h)
    echelle = min(vue_l, vue_h) / 595  # taille constante par rapport à une page A4
    marge = 12 * echelle
    place = Transformation().scale(echelle)
    place = place.translate(vue_l - marge - PASTILLE[0] * echelle, vue_h - marge - PASTILLE[1] * echelle)
    decale = {90: (l, 0), 180: (l, h), 270: (0, h)}.get(tour, (0, 0))
    return place.rotate(tour).translate(*decale).translate(float(cadre.left), float(cadre.bottom))


def feuille(titre, format, marge, e=1):
    """Feuille A4 ou A5 ; agrandie de 1/e quand `sur_une_page` doit la réduire."""
    largeur, hauteur = {"A4": (210, 297), "A5": (148.5, 210)}[format]
    return Feuille(titre, format=format if e == 1 else (largeur / e, hauteur / e), marge=marge / e)


def sur_une_page(dessiner):
    """PDF de `dessiner(e)`, réduit à `e` s'il tient ainsi sur une page ; sinon à taille normale, sur plusieurs."""
    for e in (1, 0.9, 0.8):  # plus petit ne se lit plus bien
        pdf = dessiner(e)
        if pdf.pages_count == 1:
            break
    else:
        e, pdf = 1, dessiner(1)
    lu = PdfReader(BytesIO(bytes(pdf.output())))
    if e == 1:
        return lu
    ecrit, sortie = PdfWriter(), BytesIO()
    for page in lu.pages:  # dessinée sur une page agrandie de 1/e, puis ramenée au format voulu
        ecrit.add_page(page).scale_by(e)
    ecrit.write(sortie)
    return PdfReader(sortie)


def entete(pdf, instance, acces, lignes, echelle=1):
    """En-tête d'un programme : le modèle de l'instance, sans ce qu'elle a retiré de la page de garde."""
    office, sans = acces.office, instance.garde_sans
    modele = instance.entete_programme or entete_origine()
    valeurs = {
        # Les langues vont dans le sous-titre ; un modèle qui ne les place pas les garde avec le titre.
        "titre": office.titre or office.type.nom if "{langues}" in modele else str(office),
        "langues": office.noms_langues(),
        "date": date_format(localtime(office.debut), "l j F Y, H:i").capitalize(),
        "livret": ", ".join(dict.fromkeys(r.recueil.nom for x in lignes if x.chant for r in x.chant.reference_set.all())),
        "lieu": "" if "lieu" in sans else str(office.lieu or ""),
    }
    if "{celebration}" in modele and "celebration" not in sans:
        jour = localdate(office.debut)
        demain = jour.fromordinal(jour.toordinal() + 1)
        jours = acces.jours or calendrier(jour, demain)
        possibles = choix(jours[jour], jours[demain])
        nom = possibles.get(office.celebration, possibles[""]).nom
        # Un jour sans nom propre s'appelle « Jeudi 24 décembre » : la date le dit déjà, comme un titre qui le reprend.
        repete = valeurs["date"].casefold().startswith(nom.casefold()) or nom.casefold() in valeurs["titre"].casefold()
        valeurs["celebration"] = "" if repete else nom
    if "logo" in sans:
        valeurs["logo"] = False
    if "organisation" in sans:
        valeurs["equipe"] = ""
    pdf.entete(instance, modele, valeurs, 0.8 * echelle)  # compact


def page_de_garde(acces, lignes, debuts, avant, e=1):
    """`avant` : nombre de pages de la garde elle-même. `debuts` : première page de chaque partition (None : pas de partition) ; None pour un programme seul."""
    instance, office = Instance.objects.get(), acces.office
    montre = lambda element: element not in instance.garde_sans  # noqa: E731
    pdf = feuille(str(office), "A4", 18, e)
    entete(pdf, instance, acces, lignes)
    pdf.ln(4)

    for n, x in enumerate(lignes):
        debut = debuts and debuts[n]
        textes = [(str(x.chant or x.texte), 11, "B" if x.chant else "", 0)]
        if x.chant:
            textes.append((x.chant.signature if montre("auteurs") else "", 9, "", GRIS))
            textes.append((references(x.chant), 9, "", GRIS))
            textes.append((x.texte, 10, "", 0))
        if x.source:
            textes.append((_("Même partition que « %(moment)s »") % {"moment": x.source.nom_moment}, 9, "", GRIS))
        if x.chant or x.source:
            textes.append(("" if debut or debuts is None else _("Pas de partition dans ce fichier."), 9, "", GRIS))
        numero = (str(debut) if debut else "–") if (x.chant or x.source) and debuts is not None else None
        rangee(pdf, x.nom_moment, 46, numero, textes)
    return pdf
