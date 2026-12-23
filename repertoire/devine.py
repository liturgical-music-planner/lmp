"""Moment qu'un titre laisse deviner (Kyrie, Gloria…) : proposé à la saisie, jamais imposé."""

from planning.noms import simple

# (mots du titre, mots du nom du moment), sans accents ni majuscules. Le premier moment dont le nom en contient un est retenu.
REGLES = [
    (("kyrie", "seigneur prends pitie", "seigneur, prends pitie", "seigneur aie pitie"), ("kyrie", "seigneur", "signore", "senor", "lord", "herr", "heer")),
    (("gloria", "gloire a dieu"), ("gloria", "gloire", "glory")),
    (("credo", "je crois en dieu", "symbole des apotres", "symbole de nicee"), ("credo", "symbole", "creed")),
    (("sanctus", "saint, saint", "saint saint", "saint le seigneur", "saint est le seigneur"), ("sanctus", "saint", "santo", "holy", "heilig")),
    (("agnus", "agneau de dieu"), ("agnus", "agneau", "agnello", "cordero", "lamb", "lamm", "lam gods")),
    (("alleluia",), ("alleluia",)),
    (("pater noster", "notre pere"), ("pater", "notre pere", "padre nostro", "padre nuestro", "our father", "vater unser", "onze vader")),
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
