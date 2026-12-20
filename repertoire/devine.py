"""Moment qu'un titre laisse deviner (Kyrie, Gloria…) : proposé à la saisie, jamais imposé."""

from planning.noms import simple

# (mots du titre, mots du nom du moment), sans accents ni majuscules. Le premier moment dont le nom en contient un est retenu.
REGLES = [
    (("kyrie", "seigneur prends pitie", "seigneur, prends pitie", "seigneur aie pitie"), ("kyrie", "seigneur")),
    (("gloria", "gloire a dieu"), ("gloria", "gloire")),
    (("credo", "je crois en dieu", "symbole des apotres", "symbole de nicee"), ("credo", "symbole")),
    (("sanctus", "saint, saint", "saint saint", "saint le seigneur", "saint est le seigneur"), ("sanctus", "saint")),
    (("agnus", "agneau de dieu"), ("agnus", "agneau")),
    (("alleluia",), ("alleluia",)),
    (("pater noster", "notre pere"), ("pater", "notre pere")),
]


def devinettes(moments):
    """{mot du titre: numéro du moment} pour les moments qui existent ; `socle.js` compare au titre tapé."""
    noms = [(m.pk, simple(m.nom)) for m in moments]
    trouve = {}
    for mots, noms_possibles in REGLES:
        pk = next((pk for pk, nom in noms if any(n in nom for n in noms_possibles)), None)
        if pk:
            trouve |= {mot: pk for mot in mots}
    return trouve
