"""Calendrier liturgique romain, calculé sans service externe.

Le temps liturgique (dimanches, féries, Semaine sainte…) est calculé ici. Les solennités, fêtes et
mémoires viennent de la base, où chaque instance les modifie (voir `Celebration`). Les jours d'AELF déjà
acceptés passent par-dessus (voir `calendrier_aelf`), sauf là où l'instance a fait un changement à la main.
"""

from copy import copy
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

from django.utils.timezone import localdate
from django.utils.translation import get_language, pgettext
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop as N

from socle.langues import CODES, activer_instance, langue_commune

from .calendrier_base import modifiee, nom_francais
from .models import Celebration, JourAelf

Rang, Regle, Couleur = Celebration.Rang, Celebration.Regle, Celebration.Couleur

# Préséance, du plus fort au plus faible, d'après la table des jours liturgiques.
TRIDUUM, MOBILE, GRAND_JOUR, DIMANCHE, FERIE_FORTE, FERIE = 1, 2, 3, 6, 9, 13
PRESEANCE = {
    Rang.SOLENNITE: 4,
    Rang.DEFUNTS: 4,
    Rang.FETE_SEIGNEUR: 5,
    Rang.FETE: 7,
    Rang.MEMOIRE: 10,
    Rang.FACULTATIVE: 12,
}


@dataclass
class Jour:
    date: date
    nom: str
    couleur: str
    preseance: int
    annee: str = ""
    celebration: Celebration | None = None
    facultatives: list = field(default_factory=list)

    def get_couleur_display(self):
        return Couleur(self.couleur).label

    @property
    def couleurs(self):
        """Couleur du jour, puis celles que les facultatives permettent (en Carême et avant Noël, celle du temps)."""
        autres = [self.couleur if self.preseance == FERIE_FORTE else c.couleur for c in self.facultatives]
        return list(dict.fromkeys([self.couleur, *autres]))

    def get_couleurs_display(self):
        return " / ".join(str(Couleur(c).label) for c in self.couleurs)

    @property
    def fond_signet(self):
        """Fond du signet : parts égales si plusieurs couleurs sont possibles, sinon vide (la classe de la couleur suffit)."""
        n = len(self.couleurs)
        if n < 2:
            return ""
        parts = ", ".join(f"var(--k-{c}) {i * 100 // n}% {(i + 1) * 100 // n}%" for i, c in enumerate(self.couleurs))
        return f"linear-gradient(90deg, {parts})"


def jours(n):
    return timedelta(days=n)


def paques(annee):
    """Dimanche de Pâques, calendrier grégorien (algorithme de Meeus)."""
    a, (b, c) = annee % 19, divmod(annee, 100)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    mois, jour = divmod(h + m - 7 * n + 114, 31)
    return date(annee, mois, jour + 1)


def dimanche_avant(jour):
    """Ce jour s'il est un dimanche, sinon le dimanche précédent."""
    return jour - jours((jour.weekday() + 1) % 7)


def avent(annee):
    return dimanche_avant(date(annee, 12, 24)) - jours(21)


def bapteme(annee):
    """Dimanche après l'Épiphanie ; le lundi si celle-ci tombe le 7 ou le 8 janvier."""
    dimanche = dimanche_avant(date(annee, 1, 13))
    return dimanche if dimanche.day > 8 else dimanche + jours(1)


def date_dans(celebration, annee):
    """Date normale d'une célébration cette année-là, avant report éventuel."""
    if celebration.regle == Regle.PAQUES:
        return paques(annee) + jours(celebration.decalage)
    if celebration.regle == Regle.BAPTEME:
        return bapteme(annee)
    if celebration.regle == Regle.FAMILLE:
        dimanche = dimanche_avant(date(annee, 12, 31))
        return dimanche if dimanche.day > 25 else date(annee, 12, 30)
    try:
        jour = date(annee, celebration.mois, celebration.jour)
    except ValueError:  # 29 février
        return None
    return dimanche_avant(jour + jours(6)) if celebration.regle == Regle.DIMANCHE else jour


def anglais(n):
    """« 2nd », « 23rd » : aucun modèle à traduire ne suffit. Vide dans les autres langues."""
    if get_language() != "en":
        return ""
    return f"{n}{'th' if n % 100 in (11, 12, 13) else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


@langue_commune()  # comme les célébrations en base : tous voient, cherchent et comparent les mêmes noms
def temporal(jour):
    """Le jour sans ses fêtes : dimanche, férie, Semaine sainte…"""
    annee = jour.year
    pq, av, bt = paques(annee), avent(annee), bapteme(annee)
    semaine = [_("lundi"), _("mardi"), _("mercredi"), _("jeudi"), _("vendredi"), _("samedi"), _("dimanche")][jour.weekday()]
    dimanche = jour.weekday() == 6

    def rendre(nom, couleur, preseance):
        return Jour(jour, nom[0].upper() + nom[1:], couleur, preseance)

    def semaine_de(n, dimanche_de, semaine_du, couleur, fort, faible):
        if dimanche:
            rang = pgettext("dimanche", "1er") if n == 1 else pgettext("dimanche", "%de") % n
            return rendre(_(dimanche_de) % (anglais(n) or rang), couleur, fort)
        rang = pgettext("semaine", "1re") if n == 1 else pgettext("semaine", "%de") % n
        return rendre(f"{semaine} {_(semaine_du) % (anglais(n) or rang)}", couleur, faible)

    ecart = (jour - pq).days
    if jour >= date(annee, 12, 25):
        if jour.day == 25:
            return rendre(_("Nativité du Seigneur"), Couleur.BLANC, MOBILE)
        return rendre(_("%de jour dans l'octave de Noël") % (jour.day - 24), Couleur.BLANC, FERIE_FORTE)
    if jour >= av:
        n = (jour - av).days // 7 + 1
        if jour >= date(annee, 12, 17) and not dimanche:
            return rendre(_("%(semaine)s %(jour)d décembre") % {"semaine": semaine, "jour": jour.day}, Couleur.VIOLET, FERIE_FORTE)
        couleur = Couleur.ROSE if dimanche and n == 3 else Couleur.VIOLET
        return semaine_de(n, N("%s dimanche de l'Avent"), N("de la %s semaine de l'Avent"), couleur, GRAND_JOUR, FERIE)
    if jour <= bt:
        if dimanche:
            return rendre(_("2e dimanche après la Nativité"), Couleur.BLANC, DIMANCHE)
        return rendre(_("%s du temps de Noël") % semaine, Couleur.BLANC, FERIE)
    if -46 <= ecart < -42:
        if ecart == -46:
            return rendre(_("Mercredi des Cendres"), Couleur.VIOLET, GRAND_JOUR)
        return rendre(_("%s après les Cendres") % semaine, Couleur.VIOLET, FERIE_FORTE)
    if -42 <= ecart < -7:
        n = (ecart + 42) // 7 + 1
        couleur = Couleur.ROSE if dimanche and n == 4 else Couleur.VIOLET
        return semaine_de(n, N("%s dimanche de Carême"), N("de la %s semaine de Carême"), couleur, GRAND_JOUR, FERIE_FORTE)
    if ecart == -7:
        return rendre(_("Dimanche des Rameaux et de la Passion"), Couleur.ROUGE, GRAND_JOUR)
    if -7 < ecart < 0:
        couleur = {-3: Couleur.BLANC, -2: Couleur.ROUGE}.get(ecart, Couleur.VIOLET)
        return rendre(_("%s saint") % semaine, couleur, TRIDUUM if ecart >= -3 else GRAND_JOUR)
    if ecart == 0:
        return rendre(_("Dimanche de Pâques"), Couleur.BLANC, TRIDUUM)
    if 0 < ecart < 7:
        return rendre(_("%s dans l'octave de Pâques") % semaine, Couleur.BLANC, GRAND_JOUR)
    if 7 <= ecart < 49:
        n = ecart // 7 + 1
        return semaine_de(n, N("%s dimanche de Pâques"), N("de la %s semaine de Pâques"), Couleur.BLANC, GRAND_JOUR, FERIE)
    if ecart == 49:
        return rendre(_("Dimanche de la Pentecôte"), Couleur.ROUGE, GRAND_JOUR)
    # Avant le Carême on compte depuis le Baptême ; après la Pentecôte, à rebours depuis l'Avent (34e semaine).
    if ecart < 0:
        n = (jour - dimanche_avant(bt)).days // 7 + 1
    else:
        n = 34 - (av - jours(7) - dimanche_avant(jour)).days // 7
    return semaine_de(
        n, N("%s dimanche du temps ordinaire"), N("de la %s semaine du temps ordinaire"), Couleur.VERT, DIMANCHE, FERIE
    )


def annees():
    """Les années des lectures, telles que `Jour.annee` les donne."""
    return [*(_("année %s") % lettre for lettre in "ABC"), _("année paire"), _("année impaire")]


@langue_commune()
def noms_du_jour(j):
    """Nom du jour, sans puis avec l'année, dans chaque langue : un recueil garde celle où il a été rempli."""
    noms = {j.nom, f"{j.nom}, {j.annee}"}
    n = annees().index(j.annee) if j.annee else None
    du_temps = not j.celebration and temporal(j.date).nom == j.nom
    for code in CODES:
        with activer_instance(code):
            nom = temporal(j.date).nom if du_temps else _(nom_francais(j.celebration)) if j.celebration else j.nom
            noms |= {nom} if n is None else {nom, f"{nom}, {annees()[n]}"}
    return noms


def saison(jour):
    """Temps liturgique d'un jour : clé de `repertoire.models.Temps.Saison`."""
    if jour <= bapteme(jour.year) or jour >= date(jour.year, 12, 25):
        return "noel"
    if jour >= avent(jour.year):
        return "avent"
    ecart = (jour - paques(jour.year)).days
    bornes = [(-46, "ordinaire"), (-7, "careme"), (0, "sainte"), (50, "paques")]
    return next((nom for fin, nom in bornes if ecart < fin), "ordinaire")


def nature(jour):
    """D'un `Jour` : "dimanche", "solennite", "fete" ou "semaine". Seule définition des « dimanches et fêtes » des filtres."""
    if jour.date.weekday() == 6:
        return "dimanche"
    rang = jour.celebration.rang if jour.celebration else None
    # Noël, les jours de l'octave de Pâques et le Jeudi saint ne sont pas des célébrations enregistrées.
    octave_paques = jour.preseance == GRAND_JOUR and saison(jour.date) == "paques"
    jeudi_saint = jour.preseance == TRIDUUM and jour.date.weekday() == 3
    if rang == Rang.SOLENNITE or jour.preseance == MOBILE or octave_paques or jeudi_saint:
        return "solennite"
    octave_noel = jour.date >= date(jour.date.year, 12, 26)
    return "fete" if rang in (Rang.FETE_SEIGNEUR, Rang.FETE) or octave_noel else "semaine"


def jour_celebre(jour, celebration, calendrier):
    """Le `Jour` que suit un office : celui du lendemain pour une messe anticipée, la Veillée pascale et la nuit de Noël."""
    veille = celebration == ANTICIPEE or celebration == "veillee" and jour.weekday() == 5 or celebration == "nuit" and jour.day == 24
    return calendrier[jour + jours(veille)]


def genres(offices):
    """(nature, saison) du jour célébré à chaque office, dans l'ordre : voir `models.SelonLeJour`."""
    if not offices:
        return []
    dates = [localdate(o.debut) for o in offices]
    tous = calendrier(min(dates), max(dates) + jours(1))
    celebres = [jour_celebre(jour, o.celebration, tous) for jour, o in zip(dates, offices)]
    return [(nature(j), saison_de_regle(j)) for j in celebres]


def saison_de_regle(jour):
    """La saison, plus deux cas à part pour les règles : le 2 novembre et les jours de semaine de l'octave de Pâques."""
    if jour.celebration and jour.celebration.rang == Rang.DEFUNTS:
        return "defunts"
    if jour.preseance == GRAND_JOUR and jour.date.weekday() != 6 and saison(jour.date) == "paques":
        return "octave"
    return saison(jour.date)


def preseance(celebration):
    if celebration.rang == Rang.SOLENNITE and celebration.regle == Regle.PAQUES:
        return MOBILE
    return PRESEANCE[celebration.rang]


@langue_commune()
def calendrier_annuel(annee, celebrations):
    """Tous les jours de l'année civile, avec la célébration retenue pour chacun."""
    debut = date(annee, 1, 1)
    resultat = {j: temporal(j) for j in (debut + jours(n) for n in range((date(annee + 1, 1, 1) - debut).days))}
    for j in resultat.values():
        # Le cycle des lectures change au premier dimanche de l'Avent.
        cycle = annee + (j.date >= avent(annee))
        j.annee = _("année %s") % "CAB"[cycle % 3]
        if j.date.weekday() != 6 and "vert" in j.couleur:
            j.annee = _("année impaire") if cycle % 2 else _("année paire")

    du_jour = {}
    # À rang égal, ce que l'instance a ajouté l'emporte, puis les célébrations mobiles.
    ordre = sorted(celebrations, key=lambda c: (preseance(c), c.cle is not None, c.regle != Regle.PAQUES, c.pk or 0))
    for c in ordre:
        if c.rang != Rang.SOLENNITE and (jour := date_dans(c, annee)) in resultat:
            du_jour.setdefault(jour, []).append(c)

    # Les solennités empêchées sont reportées ; les fêtes et mémoires empêchées sont omises.
    solennites = {}
    for c in sorted((c for c in ordre if c.rang == Rang.SOLENNITE), key=lambda c: (preseance(c), c.cle is None)):
        jour = date_dans(c, annee)
        if jour in resultat:
            solennites[report(c, jour, resultat, solennites, du_jour)] = c

    for jour, j in resultat.items():
        candidates = [solennites[jour]] if jour in solennites else du_jour.get(jour, [])
        if candidates and preseance(candidates[0]) < j.preseance and candidates[0].rang != Rang.FACULTATIVE:
            c = candidates[0]
            j.celebration, j.nom, j.couleur, j.preseance = c, c.nom, c.couleur, preseance(c)
            # Deux mémoires obligatoires le même jour : l'autre reste possible.
            j.facultatives = [a for a in candidates[1:] if a.rang == c.rang == Rang.MEMOIRE]
        elif j.preseance in (FERIE, FERIE_FORTE):
            # En Carême et avant Noël, les mémoires deviennent facultatives.
            j.facultatives = candidates
    return resultat


def report(celebration, jour, temporaux, solennites, du_jour):
    if preseance(celebration) < temporaux[jour].preseance and jour not in solennites:
        return jour
    pq = paques(jour.year)
    if celebration.regle == Regle.FIXE_APRES and pq - jours(7) <= jour <= pq + jours(7):
        jour = pq + jours(7)  # la recherche commence le lendemain

    def libre(j):
        return (
            j in temporaux
            and temporaux[j].preseance >= FERIE_FORTE
            and j not in solennites
            and not any(PRESEANCE[c.rang] < FERIE_FORTE for c in du_jour.get(j, []))
        )

    # Un dimanche, on reporte d'abord au lendemain ; sinon au jour libre le plus proche, avant puis après.
    sens = (1, -1) if jour.weekday() == 6 else (-1, 1)
    return next((j for n in range(1, 366) for s in sens if libre(j := jour + jours(n * s))), jour)


def par_identifiant(celebrations):
    return {c.pk: c for c in celebrations} | {c.cle: c for c in celebrations if c.cle}


def garde(tous, ligne, connues):
    """Vrai si un ajout, une modification ou une suppression faite à la main l'emporte sur AELF ce jour-là."""
    locale = tous[ligne.date].celebration
    if locale and modifiee(locale):
        return True
    if ligne.cle or ligne.celebration_id:
        reconnue = connues.get(ligne.cle or ligne.celebration_id)
        if not reconnue or modifiee(reconnue):
            return True
    # Reportée ici parce qu'un ajout de l'instance occupe sa date.
    normale = locale and tous.get(date_dans(locale, ligne.date.year))
    return bool(normale and normale.celebration and modifiee(normale.celebration))


def poser(j, ligne, connues):
    """Le jour, tel qu'AELF le donne. Les clés des célébrations, et donc les choix faits sur les offices, restent valables."""
    base = temporal(j.date)
    # AELF n'indique jamais le rose, seulement le violet qu'il remplace.
    couleur = base.couleur if (base.couleur, ligne.couleur) == (Couleur.ROSE, Couleur.VIOLET) else ligne.couleur
    if base.preseance <= GRAND_JOUR:  # Semaine sainte, octave de Pâques… : AELF les nomme autrement, c'est le même jour
        return replace(j, couleur=couleur)
    if not ligne.rang:
        ecartee = [j.celebration] if j.celebration and j.celebration.rang == Rang.MEMOIRE else []
        return replace(
            j, nom=base.nom, couleur=couleur, preseance=base.preseance, celebration=None, facultatives=ecartee + j.facultatives
        )
    reconnue = connues.get(ligne.cle or ligne.celebration_id)
    c = copy(reconnue) if reconnue else Celebration(nom=ligne.nom)  # pour l'affichage : jamais enregistrée
    c.rang, c.couleur = ligne.rang, couleur
    return replace(
        j, nom=c.nom, couleur=couleur, preseance=min(base.preseance, preseance(c)), celebration=c,
        facultatives=[f for f in j.facultatives if f.pk != c.pk],
    )


def calendrier_local(debut, fin, celebrations):
    """Années entières, sans AELF."""
    tous = {}
    for annee in range(debut.year, fin.year + 1):
        tous |= calendrier_annuel(annee, celebrations)
    return tous


def calendrier(debut, fin):
    """Jours liturgiques du début à la fin, inclus."""
    celebrations = list(Celebration.objects.all())
    tous = calendrier_local(debut, fin, celebrations)
    connues = par_identifiant(celebrations)
    lignes = JourAelf.objects.filter(etat=JourAelf.Etat.APPLIQUE, date__range=(debut, fin))
    poses = {x.date: poser(tous[x.date], x, connues) for x in lignes if not garde(tous, x, connues)}
    return {jour: poses.get(jour, j) for jour, j in tous.items() if debut <= jour <= fin}


ANTICIPEE, MARIE = "anticipee", "marie"


def anticipable(j, demain):
    """Dimanche, solennité ou fête dont on peut célébrer la messe la veille au soir."""
    if j.preseance == TRIDUUM or demain.preseance == TRIDUUM:
        return False
    rangs = (Rang.SOLENNITE, Rang.FETE_SEIGNEUR, Rang.FETE)
    return (
        demain.date.weekday() == 6
        or demain.preseance == MOBILE  # Noël
        or bool(demain.celebration and demain.celebration.rang in rangs)
    )


def anticipee_par_defaut(j, demain):
    """Pour une série : seulement les veilles de dimanche et de solennité, si le jour même ne l'emporte pas."""
    if not anticipable(j, demain) or demain.preseance == PRESEANCE[Rang.FETE]:
        return False
    dimanche = demain.date.weekday() == 6
    if demain.preseance == PRESEANCE[Rang.FETE_SEIGNEUR] and not dimanche:
        return False
    return demain.preseance < j.preseance or (dimanche and demain.preseance == j.preseance)


def premieres_vepres(j, demain):
    """Les vêpres du jour `j` sont celles, anticipées, du dimanche ou de la solennité de `demain`. À égalité de rang, le jour même l'emporte."""
    # Égalité permise au seul dernier jour de l'octave de Pâques, avant le deuxième dimanche.
    return anticipee_par_defaut(j, demain) and (demain.preseance < j.preseance or demain.preseance == GRAND_JOUR)


@langue_commune()
def choix(j, demain):
    """Célébrations possibles ce jour-là : clé enregistrée sur l'office -> jour liturgique célébré."""

    def variante(nom, **champs):
        return replace(j, nom=nom, celebration=None, facultatives=[], **champs)

    possibles = {"": j}
    ecart = (j.date - paques(j.date.year)).days
    if (j.date.month, j.date.day) == (12, 24):
        possibles["nuit"] = replace(demain, nom=_("%s, messe de la nuit") % demain.nom)
    elif (j.date.month, j.date.day) == (12, 25):
        possibles["nuit"] = replace(j, nom=_("%s, messe de la nuit") % j.nom)
        possibles["aurore"] = replace(j, nom=_("%s, messe de l'aurore") % j.nom)
    elif ecart == -3:
        possibles["chrismale"] = variante(_("Messe chrismale"))
        possibles["cene"] = variante(_("Messe du soir en mémoire de la Cène du Seigneur"))
    elif ecart in (-1, 0):
        possibles["veillee"] = variante(_("Veillée pascale"), couleur=Couleur.BLANC, annee=demain.annee)
    for c in j.facultatives:
        # En Carême et avant Noël, on garde la couleur du temps.
        couleur = j.couleur if j.preseance == FERIE_FORTE else c.couleur
        possibles[f"c{c.pk}"] = replace(j, nom=c.nom, couleur=couleur, celebration=c, facultatives=[])
    if j.preseance == FERIE and j.date.weekday() == 5 and j.couleur == Couleur.VERT:
        possibles[MARIE] = variante(_("Mémoire de la Vierge Marie le samedi"), couleur=Couleur.BLANC)
    if anticipable(j, demain):
        possibles[ANTICIPEE] = replace(demain, nom=_("%s – anticipée la veille au soir") % demain.nom, facultatives=[])
    return possibles
