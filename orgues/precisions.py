"""Ce que vise un signalement : claviers, jeux et notes, choisis d'après la composition de l'orgue.

Le choix est gardé en toutes lettres : il reste juste si la composition est corrigée ensuite.
"""

from django.utils.translation import gettext as _

from .inventaire import lire_composition

GAMME = ["Do", "Do♯", "Ré", "Ré♯", "Mi", "Fa", "Fa♯", "Sol", "Sol♯", "La", "La♯", "Si"]
NOTES = [f"{GAMME[n % 12]}{n // 12 + 1}" for n in range(61)]  # cinq octaves ; un pédalier s'arrête avant


def proposer(orgue, donnees):
    """De quoi afficher les choix, cochés selon `donnees` (envoi d'un formulaire). Rien si la composition n'est pas listée."""
    claviers = lire_composition(orgue.composition)[0] if orgue else []
    if not claviers:
        return None
    coches = {nom: set(donnees.getlist(nom)) for nom in ("clavier", "jeu", "note")}
    return {
        "claviers": [
            {
                "valeur": str(n),
                "nom": f"{c['numero']} {c['nom']}".strip(),
                "coche": str(n) in coches["clavier"],
                "jeux": [
                    {"valeur": f"{n}-{i}", "nom": f"{nom} {hauteur}".strip(), "coche": f"{n}-{i}" in coches["jeu"]}
                    for i, (nom, hauteur, _remarque) in enumerate(c["jeux"])
                ],
            }
            for n, c in enumerate(claviers)
        ],
        "notes": [
            {"valeur": str(n), "nom": nom, "noire": "♯" in nom, "repere": nom if n % 12 == 0 else "", "coche": str(n) in coches["note"]}
            for n, nom in enumerate(NOTES)
        ],
    }


def resumer(choix):
    """[[titre, texte]] de ce qui est coché ; « tous » et « de … à … » plutôt qu'une longue liste."""
    if not choix:
        return []
    claviers = choix["claviers"]
    jeux = [f"{c['nom']} : {enumerer(c['jeux'], _('tous'))}" for c in claviers if any(j["coche"] for j in c["jeux"])]
    textes = [
        [_("Claviers"), enumerer(claviers, _("tous"))],
        [_("Jeux"), " ; ".join(jeux)],
        [_("Notes"), enumerer(choix["notes"], _("toutes"), suites=True)],
    ]
    return [[titre, texte] for titre, texte in textes if texte]


def enumerer(elements, tout, suites=False):
    if all(e["coche"] for e in elements):
        return tout
    groupes, precedent = [], None
    for n, e in enumerate(elements):
        if e["coche"]:
            if suites and precedent == n - 1:
                groupes[-1].append(e["nom"])
            else:
                groupes.append([e["nom"]])
            precedent = n
    return ", ".join(_("%s à %s") % (g[0], g[-1]) if len(g) > 2 else ", ".join(g) for g in groupes)
