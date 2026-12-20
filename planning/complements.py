"""Ce que d'autres modules ajoutent au planning, sans qu'il les connaisse.

Chaque fonction de `OFFICE` reçoit (request, office, exterieur, jeton) et renvoie du HTML sûr, ou "".
`exterieur` et `jeton` sont vides sur la page d'un office, remplis sur la page d'un lien d'accès.
Chaque fonction de `CHANGEMENTS` reçoit (request, offices), déjà enregistrés mais pas encore validés, quand ils
viennent d'être créés, déplacés ou rétablis. Elle renvoie les raisons de tout annuler, s'il y en a.
Chaque fonction de `ACCES` reçoit (request, extérieur, jeton) et renvoie du HTML sûr pour la page de son lien, ou "".
Chaque fonction de `RAPPELS` est appelée une fois par jour avec (instance, dates) ; `dates(délai)` donne les jours qui
entrent dans ce délai. Elle renvoie des avis : (destinataire, texte, lien).
"""

OFFICE = []
CHANGEMENTS = []
ACCES = []
RAPPELS = []


def refus(request, offices):
    return [texte for c in CHANGEMENTS for texte in c(request, offices)]


def complements(request, office, exterieur=None, jeton=""):
    return [c(request, office, exterieur, jeton) for c in OFFICE]
