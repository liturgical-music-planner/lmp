"""Frise de l'occupation : une ligne par orgue, groupées par lieu ; les créneaux sont placés en pourcentage de la période affichée."""

from datetime import datetime, time, timedelta
from itertools import groupby

from django.utils.timezone import localdate, localtime, make_aware

from .models import Reservation

ECHELLES = ("day", "week", "month")
LARGEUR_MIN = 4  # % : un créneau très court reste cliquable à l'échelle du jour


def periode_frise(echelle, jour, debut_semaine):
    """Premier jour, nombre de jours, puis un jour de la période précédente et de la suivante."""
    if echelle == "day":
        debut, n = jour, 1
    elif echelle == "week":
        debut, n = debut_semaine, 7
    else:
        debut = jour.replace(day=1)
        n = ((debut + timedelta(days=31)).replace(day=1) - debut).days
    return debut, n, debut - timedelta(days=1), debut + timedelta(days=n)


def heures(lignes, jour):
    """Plage d'heures affichée : 7 h à 22 h, élargie à ce qui dépasse."""
    h0, h1 = 7, 22
    for x in lignes:
        d, f = localtime(x["debut"]), localtime(x["fin"])
        h0 = min(h0, d.hour if d.date() == jour else 0)
        h1 = max(h1, f.hour + bool(f.minute) if f.date() == jour else 24)
    return h0, h1


def concerne(x, orgue, siens):
    """Même règle que `chercher_genes` : les offices des lieux qui occupent le sien, ses réservations et celles d'un autre lieu occupant."""
    if "office" in x:
        return x["office"].lieu_id in siens
    if "entretien" in x:
        return x["entretien"].orgue_id == orgue.pk
    r = x["reservation"]
    return r.orgue_id == orgue.pk or r.orgue.lieu_id in siens - {orgue.lieu_id}


def genre(x):
    if "office" in x:
        return "office"
    r = x.get("reservation")
    return "entretien" if r is None or r.entretien_id or r.nature == Reservation.Nature.ENTRETIEN else "reservation"


def dessiner(orgues, occupants, lignes, entretiens, echelle, debut, n, peut):
    """Colonnes (heures ou jours) et, par lieu, les lignes d'orgues avec leurs barres réparties sur des couloirs sans recouvrement."""
    aujourdhui, maintenant = localdate(), localtime()
    jours = [debut + timedelta(days=i) for i in range(n)]
    h0, h1 = heures(lignes, debut) if echelle == "day" else (0, 24)
    # Les entretiens sans créneau prennent toute la journée.
    sans = [
        {"entretien": e, "debut": make_aware(datetime.combine(max(e.date, debut), time.min)), "fin": make_aware(datetime.combine(min(e.date_fin or e.date, jours[-1]), time(23, 59)))}
        for e in entretiens
    ]

    def etendue(x):
        d, f = localtime(x["debut"]), localtime(x["fin"])
        if echelle != "day":  # des jours entiers : les heures sont écrites dans la barre
            i = min(max((d.date() - debut).days, 0), n - 1)
            j = min(max(((f - timedelta(seconds=1)).date() - debut).days, i), n - 1)
            return i * 100 / n, (j + 1) * 100 / n
        part = lambda t: 0 if t.date() < debut else 100 if t.date() > debut else min(max((t.hour + t.minute / 60 - h0) / (h1 - h0), 0), 1) * 100  # noqa: E731
        gauche = min(part(d), 100 - LARGEUR_MIN)
        return gauche, max(part(f), gauche + LARGEUR_MIN)

    def cases():
        """Les vides cliquables : une heure ou un jour, jamais dans le passé."""
        for i in range(h1 - h0 if echelle == "day" else n):
            jour = debut if echelle == "day" else jours[i]
            heure = h0 + i if echelle == "day" else None
            if not peut or jour < aujourdhui or (heure is not None and jour == aujourdhui and heure <= maintenant.hour):
                continue
            total = h1 - h0 if echelle == "day" else n
            yield {"jour": jour, "heure": heure, "de": f"{heure:02}:00" if heure is not None else "", "a": f"{min(heure + 1, 23):02}:{'59' if heure == 23 else '00'}" if heure is not None else "", "gauche": f"{i * 100 / total:.3f}", "largeur": f"{100 / total:.3f}"}

    def ligne(orgue):
        couloirs, barres = [], []
        siennes = [(etendue(x), x) for x in [*sans, *lignes] if concerne(x, orgue, occupants[orgue.lieu_id])]
        for (gauche, droite), x in sorted(siennes, key=lambda c: (c[0][0], c[1]["debut"])):
            couloir = next((k for k, fin in enumerate(couloirs) if fin <= gauche + 0.001), len(couloirs))
            couloirs[couloir : couloir + 1] = [droite]
            barres.append(x | {"genre": genre(x), "gauche": f"{gauche:.3f}", "largeur": f"{droite - gauche:.3f}", "couloir": couloir})
        # Un couloir de plus, toujours vide : on peut réserver même un jour déjà rempli.
        return {"orgue": orgue, "barres": barres, "cases": list(cases()), "couloirs": len(couloirs) + 1}

    if echelle == "day":
        colonnes = [{"heure": h} for h in range(h0, h1)]
    else:
        colonnes = [{"jour": j} for j in jours]
    return {"colonnes": colonnes, "lieux": [(lieu, [ligne(o) for o in siens]) for lieu, siens in groupby(orgues, key=lambda o: o.lieu)]}
