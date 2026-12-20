"""Équipes du planning, et tableau du mois : une ligne par jour, une colonne par horaire régulier d'un type d'office."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.utils.timezone import localtime, now
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from socle.models import trier

from .models import TypeOffice

REGULIER = 4  # fois dans le mois pour qu'un horaire ait sa colonne
COLONNES, LIGNE, RESUME = TypeOffice.Affichage.COLONNES, TypeOffice.Affichage.LIGNE, TypeOffice.Affichage.RESUME

# Rang d'une place : toujours visible, masquée si la colonne est réduite, ou seulement sous « +x ».
VISIBLE, REDUITE, RESTE = 0, 1, 2


@dataclass
class Colonne:
    type: TypeOffice
    heure: str  # vide : pas d'horaire régulier, l'heure est écrite dans la case
    rang: str  # heure qui range la colonne : la sienne, ou l'horaire médian de ses offices
    resume: bool
    places: list = field(default_factory=list)  # (fonction, nombre, rang)

    @property
    def largeur(self):
        return sum(n for _f, n, _r in self.places) or 1


def preparer(offices):
    """Complète chaque office (heure, équipe, état) et renvoie les personnes avec leur nombre de services."""
    prenoms = defaultdict(set)
    for o in offices:
        o.equipe = list(o.poste_set.all())
        for p in o.equipe:
            if p.personne:
                prenoms[p.personne.prenom].add(p.personne_id)
    personnes = {}
    for o in offices:
        o.heure = localtime(o.debut).strftime("%H:%M")
        o.passe = o.fin <= now()  # plus rien à pourvoir, ni à compter
        for p in o.equipe:
            t = p.titulaire
            if not t:
                continue
            cle = f"u{p.personne_id}" if p.personne else f"e{p.exterieur_id}"
            if cle not in personnes:
                court, initiale = (t.prenom, f"{t.nom[:1]}.") if p.personne else (t.nom, "")
                personnes[cle] = {"cle": cle, "titulaire": t, "nom": str(t), "court": court, "initiale": initiale, "style": t.style, "n": 0}
                # Deux personnes au même prénom gardent toujours leur initiale.
                personnes[cle]["homonyme"] = bool(p.personne) and len(prenoms[t.prenom]) > 1
            p.qui = personnes[cle]
            if not o.annule and not o.passe:
                p.qui["n"] += 1
        o.groupes = par_fonction(o)
        o.manque = 0 if o.passe else sum(not p.titulaire for p in o.equipe)
        if o.annule:
            o.etat = ("", _("Annulé"))
        elif o.passe:
            o.etat = ("", _("Passé"))
        elif o.manque:
            o.etat = ("al", ngettext("%d à pourvoir", "%d à pourvoir", o.manque) % o.manque)
        elif any(not p.confirme for p in o.equipe):
            o.etat = ("at", _("À confirmer"))
        else:
            o.etat = ("ok", _("Complet"))
    ordre = {t: i for i, t in enumerate(trier(p["titulaire"] for p in personnes.values()))}
    return sorted((p for p in personnes.values() if p["n"]), key=lambda p: ordre[p["titulaire"]])


def par_fonction(office):
    groupes = {}
    for p in office.equipe:
        groupes.setdefault(p.fonction, []).append(p)
    return groupes


def colonnes(offices, choisi):
    """`choisi` : un type ou un groupe est sélectionné ; tout s'affiche alors en colonnes."""
    par_type = defaultdict(lambda: defaultdict(list))
    for o in offices:
        par_type[o.type][o.heure].append(o)
    resultat = []
    for type_office, horaires in par_type.items():
        affichage = COLONNES if choisi else type_office.affichage
        if affichage == LIGNE:
            continue
        reguliers = {h: liste for h, liste in horaires.items() if len(liste) >= REGULIER}
        if affichage == RESUME or not reguliers:
            heure = max(reguliers, key=lambda h: len(reguliers[h])) if reguliers else ""
            reguliers = {heure: [o for liste in horaires.values() for o in liste]}
        for heure, liste in reguliers.items():
            colonne = Colonne(type_office, heure, heure or sorted(o.heure for o in liste)[len(liste) // 2], affichage == RESUME)
            if not colonne.resume:
                colonne.places = places([o for o in liste if not o.annule])
            resultat.append(colonne)
    return sorted(resultat, key=lambda c: (c.rang, c.type.nom))


def places(offices):
    """Nombre habituel (médiane) de personnes par fonction."""
    nombres = defaultdict(list)
    for o in offices:
        for fonction, n in Counter(p.fonction for p in o.equipe).items():
            nombres[fonction].append(n)
    fonctions = sorted(nombres, key=lambda f: (f.ordre, f.nom))
    return [(f, sorted(nombres[f])[len(nombres[f]) // 2], VISIBLE if i < 2 else REDUITE) for i, f in enumerate(fonctions)]


def minutes(heure):
    return int(heure[:2]) * 60 + int(heure[3:])


def colonne_de(office, cols):
    """Un horaire inhabituel va dans la colonne du même type la plus proche."""
    siennes = [c for c in cols if c.type == office.type]
    return min(siennes, key=lambda c: abs(minutes(c.heure) - minutes(office.heure)) if c.heure else 0, default=None)


def case(office, colonne):
    """Les places de la colonne dans l'ordre (None : pas de poste), puis le reste de l'équipe."""
    groupes = par_fonction(office)
    seule = len(colonne.places) == 1
    cellules = []
    for fonction, n, rang in colonne.places:
        postes = groupes.get(fonction, [])
        for i in range(n):
            visible = i < 2 if seule else i == 0 and rang == VISIBLE
            cellules.append((postes[i] if i < len(postes) else None, VISIBLE if visible else REDUITE))
        groupes[fonction] = postes[n:]
    cellules += [(p, RESTE) for postes in groupes.values() for p in postes]
    return {
        "office": office,
        "cellules": cellules,
        "heure": office.heure != colonne.heure,
        "inhabituel": bool(colonne.heure) and office.heure != colonne.heure,
        "titre": office.particularites,
    }


def tableau(jours, choisi, aujourdhui):
    """`jours` : (date, jour liturgique, offices). Renvoie les colonnes et les lignes du tableau."""
    cols = colonnes([o for _j, _l, offices in jours for o in offices], choisi)
    lignes = []
    for j, liturgie, offices in jours:
        cases = {id(c): [] for c in cols}
        seuls = []
        for o in offices:
            c = colonne_de(o, cols)
            if c:
                cases[id(c)].append(case(o, c))
            else:
                seuls.append((o, par_fonction(o)))
        lignes.append(
            {
                "date": j,
                "liturgie": liturgie,
                # Dimanches, solennités et fêtes : les autres célébrations restent au survol.
                "fete": j.weekday() == 6 or liturgie.preseance <= 7,
                "aujourdhui": j == aujourdhui,
                "cases": [(c, cases[id(c)]) for c in cols],
                "seuls": seuls,
                "hauteur": 1 + len(seuls),
            }
        )
    return cols, lignes


def detail(offices):
    """Semaine, et page d'un type à horaire unique : les fonctions en colonnes, une ligne par office."""
    fonctions = sorted({p.fonction for o in offices for p in o.equipe}, key=lambda f: (f.ordre, f.nom))
    for o in offices:
        groupes = par_fonction(o)
        o.par_fonction = [(f, groupes.get(f, [])) for f in fonctions]
    return fonctions
